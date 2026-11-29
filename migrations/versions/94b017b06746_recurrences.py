"""recurrences

Revision ID: 94b017b06746
Revises: 3514ef070f4e
Create Date: 2026-11-29 13:50:58.157407

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "94b017b06746"
down_revision: str | Sequence[str] | None = "3514ef070f4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_SOURCES = "'manual', 'quick_entry', 'api', 'migration'"
NEW_SOURCES = "'manual', 'quick_entry', 'api', 'migration', 'recurrence'"


def _replace_source_check(sources: str) -> None:
    # SQLite cannot alter a CHECK constraint: batch mode recreates the table with the new one.
    with op.batch_alter_table("transactions", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_transactions_source"), type_="check")
        batch_op.create_check_constraint(op.f("ck_transactions_source"), f"source IN ({sources})")


def upgrade() -> None:
    _replace_source_check(NEW_SOURCES)
    op.create_table(
        "recurrences",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("is_estimate", sa.Boolean(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("to_account_id", sa.Integer(), nullable=True),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("description", sa.String(length=120), nullable=True),
        sa.Column("payee", sa.String(length=120), nullable=True),
        sa.Column("frequency", sa.String(length=16), nullable=False),
        sa.Column("anchor_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("days_of_month", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("loan_id", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "(kind = 'transfer') = (category_id IS NULL)", name=op.f("ck_recurrences_category")
        ),
        sa.CheckConstraint(
            "(kind = 'transfer') = (to_account_id IS NOT NULL)",
            name=op.f("ck_recurrences_transfer_target"),
        ),
        sa.CheckConstraint(
            "frequency IN ('weekly', 'biweekly', 'monthly', 'semimonthly', 'yearly')",
            name=op.f("ck_recurrences_frequency"),
        ),
        sa.CheckConstraint(
            "kind IN ('income', 'expense', 'transfer')", name=op.f("ck_recurrences_kind")
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_recurrences_amount_positive")),
        sa.CheckConstraint(
            "ends_on IS NULL OR anchor_on <= ends_on", name=op.f("ck_recurrences_dates")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_recurrences_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_recurrences_category_id_categories"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["loan_id"],
            ["loans.id"],
            name=op.f("fk_recurrences_loan_id_loans"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["to_account_id"],
            ["accounts.id"],
            name=op.f("fk_recurrences_to_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_recurrences_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recurrences")),
        sa.UniqueConstraint("loan_id", name=op.f("uq_recurrences_loan_id")),
    )
    with op.batch_alter_table("recurrences", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_recurrences_account_id"), ["account_id"])
        batch_op.create_index(batch_op.f("ix_recurrences_category_id"), ["category_id"])
        batch_op.create_index(batch_op.f("ix_recurrences_to_account_id"), ["to_account_id"])
        batch_op.create_index(batch_op.f("ix_recurrences_user_id"), ["user_id"])

    op.create_table(
        "recurrence_occurrences",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("recurrence_id", sa.Integer(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "(status = 'confirmed') = (transaction_id IS NOT NULL)",
            name=op.f("ck_recurrence_occurrences_transaction"),
        ),
        sa.CheckConstraint(
            "status IN ('confirmed', 'skipped')", name=op.f("ck_recurrence_occurrences_status")
        ),
        sa.ForeignKeyConstraint(
            ["recurrence_id"],
            ["recurrences.id"],
            name=op.f("fk_recurrence_occurrences_recurrence_id_recurrences"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name=op.f("fk_recurrence_occurrences_transaction_id_transactions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_recurrence_occurrences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recurrence_occurrences")),
        sa.UniqueConstraint(
            "recurrence_id", "due_on", name="uq_recurrence_occurrences_recurrence_id_due_on"
        ),
        sa.UniqueConstraint(
            "transaction_id", name=op.f("uq_recurrence_occurrences_transaction_id")
        ),
    )
    with op.batch_alter_table("recurrence_occurrences", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_recurrence_occurrences_user_id"), ["user_id"])


def downgrade() -> None:
    with op.batch_alter_table("recurrence_occurrences", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_recurrence_occurrences_user_id"))

    op.drop_table("recurrence_occurrences")
    with op.batch_alter_table("recurrences", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_recurrences_user_id"))
        batch_op.drop_index(batch_op.f("ix_recurrences_to_account_id"))
        batch_op.drop_index(batch_op.f("ix_recurrences_category_id"))
        batch_op.drop_index(batch_op.f("ix_recurrences_account_id"))

    op.drop_table("recurrences")
    # Fails while any transaction still has the `recurrence` source: change those first.
    _replace_source_check(OLD_SOURCES)
