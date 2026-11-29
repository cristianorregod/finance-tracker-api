"""transactions and entries

Revision ID: 71a045d6dfc5
Revises: b9630c66d355
Create Date: 2026-11-28 22:07:51.239133

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "71a045d6dfc5"
down_revision: str | Sequence[str] | None = "b9630c66d355"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "transactions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("occurred_on", sa.Date(), nullable=False),
        sa.Column("description", sa.String(length=120), nullable=False),
        sa.Column("payee", sa.String(length=120), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("group_id", sa.String(length=36), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("source_ref", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "(kind IN ('expense', 'income', 'refund')) = (category_id IS NOT NULL)",
            name=op.f("ck_transactions_category"),
        ),
        sa.CheckConstraint(
            "kind IN ('income', 'expense', 'refund', 'transfer', 'adjustment')",
            name=op.f("ck_transactions_kind"),
        ),
        sa.CheckConstraint(
            "source IN ('manual', 'quick_entry', 'api', 'migration')",
            name=op.f("ck_transactions_source"),
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_transactions_category_id_categories"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_transactions_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transactions")),
    )
    with op.batch_alter_table("transactions", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_transactions_category_id"), ["category_id"])
        batch_op.create_index(batch_op.f("ix_transactions_group_id"), ["group_id"])
        batch_op.create_index(
            "ix_transactions_user_id_occurred_on", ["user_id", "occurred_on", "id"]
        )

    op.create_table(
        "transaction_entries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("amount_base", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("amount <> 0", name=op.f("ck_transaction_entries_amount_not_zero")),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_transaction_entries_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name=op.f("fk_transaction_entries_transaction_id_transactions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transaction_entries")),
    )
    with op.batch_alter_table("transaction_entries", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_transaction_entries_account_id"), ["account_id"])
        batch_op.create_index(
            batch_op.f("ix_transaction_entries_transaction_id"), ["transaction_id"]
        )


def downgrade() -> None:
    op.drop_table("transaction_entries")
    op.drop_table("transactions")
