"""fund categories

Revision ID: a306cdc7334a
Revises: b5eb8ba71bf0
Create Date: 2026-11-29 13:35:30.239011

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a306cdc7334a"
down_revision: str | Sequence[str] | None = "b5eb8ba71bf0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fund_categories",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "ends_on IS NULL OR starts_on <= ends_on", name=op.f("ck_fund_categories_dates")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_fund_categories_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_fund_categories_category_id_categories"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_fund_categories_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fund_categories")),
    )
    with op.batch_alter_table("fund_categories", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_fund_categories_account_id"), ["account_id"])
        batch_op.create_index(batch_op.f("ix_fund_categories_category_id"), ["category_id"])
        batch_op.create_index(batch_op.f("ix_fund_categories_user_id"), ["user_id"])


def downgrade() -> None:
    with op.batch_alter_table("fund_categories", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_fund_categories_user_id"))
        batch_op.drop_index(batch_op.f("ix_fund_categories_category_id"))
        batch_op.drop_index(batch_op.f("ix_fund_categories_account_id"))

    op.drop_table("fund_categories")
