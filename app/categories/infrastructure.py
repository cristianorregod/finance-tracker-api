"""SQLAlchemy persistence for categories."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.categories.domain import Category, CategoryKind, CategoryValues, normalize_name
from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError

_KIND_VALUES = ", ".join(f"'{kind.value}'" for kind in CategoryKind)


class CategoryModel(Base):
    __tablename__ = "categories"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_KIND_VALUES})", name="kind"),
        # Names are unique among siblings: within a group (this constraint also indexes
        # parent_id) and, for groups, per user. Groups need a partial index because a unique
        # constraint treats every NULL parent_id as distinct.
        UniqueConstraint(
            "parent_id", "normalized_name", name="uq_categories_parent_id_normalized_name"
        ),
        Index(
            "uq_categories_group_name",
            "user_id",
            "normalized_name",
            unique=True,
            sqlite_where=text("parent_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    name: Mapped[str] = mapped_column(String(60))
    # Case-folded name for case-insensitive uniqueness. Case folding can turn one character
    # into up to three, hence the wider column.
    normalized_name: Mapped[str] = mapped_column(String(180))
    kind: Mapped[str] = mapped_column(String(16))
    icon: Mapped[str | None] = mapped_column(String(50))
    color: Mapped[str | None] = mapped_column(String(32))
    sort_order: Mapped[int] = mapped_column(default=0)
    is_archived: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_category(row: CategoryModel) -> Category:
    return Category(
        id=row.id,
        user_id=row.user_id,
        parent_id=row.parent_id,
        name=row.name,
        kind=CategoryKind(row.kind),
        icon=row.icon,
        color=row.color,
        sort_order=row.sort_order,
        is_archived=row.is_archived,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _apply(row: CategoryModel, values: CategoryValues) -> None:
    row.parent_id = values.parent_id
    row.name = values.name
    row.normalized_name = normalize_name(values.name)
    row.kind = values.kind.value
    row.icon = values.icon
    row.color = values.color
    row.sort_order = values.sort_order


_ORDER = (CategoryModel.sort_order, CategoryModel.normalized_name, CategoryModel.id)


class SqlAlchemyCategoryRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, category_id: int) -> Category | None:
        row = self._session.scalar(
            select(CategoryModel).where(
                CategoryModel.id == category_id, CategoryModel.user_id == user_id
            )
        )
        return _to_category(row) if row is not None else None

    def list_for_user(self, user_id: int) -> list[Category]:
        query = select(CategoryModel).where(CategoryModel.user_id == user_id).order_by(*_ORDER)
        return [_to_category(row) for row in self._session.scalars(query)]

    def has_any(self, user_id: int) -> bool:
        query = select(CategoryModel.id).where(CategoryModel.user_id == user_id).limit(1)
        return self._session.scalar(query) is not None

    def children_of(self, category_id: int) -> list[Category]:
        query = (
            select(CategoryModel).where(CategoryModel.parent_id == category_id).order_by(*_ORDER)
        )
        return [_to_category(row) for row in self._session.scalars(query)]

    def name_taken(
        self, user_id: int, parent_id: int | None, name: str, *, exclude_id: int | None = None
    ) -> bool:
        query = select(CategoryModel.id).where(
            CategoryModel.user_id == user_id,
            CategoryModel.normalized_name == normalize_name(name),
            CategoryModel.parent_id.is_(None)
            if parent_id is None
            else CategoryModel.parent_id == parent_id,
        )
        if exclude_id is not None:
            query = query.where(CategoryModel.id != exclude_id)
        return self._session.scalar(query.limit(1)) is not None

    def add(self, *, user_id: int, values: CategoryValues, now: datetime) -> Category:
        row = CategoryModel(user_id=user_id, is_archived=False, created_at=now, updated_at=now)
        _apply(row, values)
        self._session.add(row)
        self._flush()
        return _to_category(row)

    def update(self, category_id: int, *, values: CategoryValues, now: datetime) -> Category:
        row = self._session.get_one(CategoryModel, category_id)
        _apply(row, values)
        row.updated_at = now
        self._flush()
        return _to_category(row)

    def set_archived(self, category_ids: Sequence[int], *, archived: bool, now: datetime) -> None:
        self._session.execute(
            update(CategoryModel)
            .where(CategoryModel.id.in_(category_ids), CategoryModel.is_archived != archived)
            .values(is_archived=archived, updated_at=now)
        )

    def move_children(self, source_id: int, target_id: int, *, now: datetime) -> None:
        self._session.execute(
            update(CategoryModel)
            .where(CategoryModel.parent_id == source_id)
            .values(parent_id=target_id, updated_at=now)
        )
        self._flush()

    def delete(self, category_id: int) -> None:
        self._session.delete(self._session.get_one(CategoryModel, category_id))
        self._session.flush()

    def is_in_use(self, category_id: int) -> bool:
        # Transactions arrive in Phase 2 unit 4; until that table exists no category can be
        # used. Unit 4 must replace this with a query on `transactions.category_id`.
        return False

    def reassign_movements(self, source_id: int, target_id: int) -> int:
        # Transactions arrive in Phase 2 unit 4, so there is nothing to move yet. Unit 4 must
        # replace this with an UPDATE of `transactions.category_id`.
        return 0

    def _flush(self) -> None:
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent write of the same name.
            raise ConflictError("A category with this name already exists in this group") from exc
