"""fund account type

Revision ID: 2d345565fb9f
Revises: 71a045d6dfc5
Create Date: 2026-11-29 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2d345565fb9f"
down_revision: str | Sequence[str] | None = "71a045d6dfc5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TYPES = "'checking', 'savings', 'cash', 'digital_wallet', 'investment', 'credit_card'"
NEW_TYPES = "'checking', 'savings', 'cash', 'digital_wallet', 'investment', 'fund', 'credit_card'"


def _replace_type_check(types: str) -> None:
    # SQLite cannot alter a CHECK constraint: batch mode recreates the table with the new one.
    with op.batch_alter_table("accounts", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_accounts_type"), type_="check")
        batch_op.create_check_constraint(op.f("ck_accounts_type"), f"type IN ({types})")


def upgrade() -> None:
    _replace_type_check(NEW_TYPES)


def downgrade() -> None:
    # Fails while any account still has the `fund` type: change or delete those first.
    _replace_type_check(OLD_TYPES)
