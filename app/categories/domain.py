"""Category domain model and the ports its use cases depend on.

Categories form at most two levels: a group (no parent) and its categories. A category
always has the kind (income or expense) of its group.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

MAX_NAME_LENGTH = 60
MAX_ICON_LENGTH = 50
MAX_COLOR_LENGTH = 32


class CategoryKind(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"


def normalize_name(name: str) -> str:
    """Key used for case-insensitive name uniqueness (Unicode-aware, unlike SQLite LOWER)."""
    return name.strip().casefold()


@dataclass(frozen=True, slots=True)
class CategoryValues:
    """Validated category attributes, ready to persist."""

    parent_id: int | None
    name: str
    kind: CategoryKind
    icon: str | None
    color: str | None
    sort_order: int


@dataclass(frozen=True, slots=True)
class Category:
    id: int
    user_id: int
    parent_id: int | None
    name: str
    kind: CategoryKind
    icon: str | None
    color: str | None
    sort_order: int
    is_archived: bool
    created_at: datetime
    updated_at: datetime

    @property
    def is_group(self) -> bool:
        return self.parent_id is None


@dataclass(frozen=True, slots=True)
class CategoryNode:
    """A group and its categories."""

    group: Category
    children: tuple[Category, ...]


class CategoryRepository(Protocol):
    def get(self, user_id: int, category_id: int) -> Category | None:
        """The category if it exists and belongs to ``user_id``."""
        ...

    def list_for_user(self, user_id: int) -> list[Category]:
        """Every category of the user (archived included) by sort order, then name."""
        ...

    def has_any(self, user_id: int) -> bool: ...

    def children_of(self, category_id: int) -> list[Category]: ...

    def name_taken(
        self, user_id: int, parent_id: int | None, name: str, *, exclude_id: int | None = None
    ) -> bool:
        """Whether a sibling (same parent, or another group when ``parent_id`` is None) already
        uses the name."""
        ...

    def add(self, *, user_id: int, values: CategoryValues, now: datetime) -> Category:
        """Persist a new category. Raises ConflictError if a sibling has the same name."""
        ...

    def update(self, category_id: int, *, values: CategoryValues, now: datetime) -> Category:
        """Replace the attributes. Raises ConflictError if a sibling has the same name."""
        ...

    def set_archived(
        self, category_ids: Sequence[int], *, archived: bool, now: datetime
    ) -> None: ...

    def move_children(self, source_id: int, target_id: int, *, now: datetime) -> None:
        """Re-parent every category of group ``source_id`` under group ``target_id``."""
        ...

    def delete(self, category_id: int) -> None: ...


class CategoryUsage(Protocol):
    def is_in_use(self, category_id: int) -> bool:
        """Whether any transaction references the category."""
        ...

    def reassign_movements(self, source_id: int, target_id: int) -> int:
        """Point every transaction of ``source_id`` to ``target_id``. Returns how many moved."""
        ...


class CategoryReferences(Protocol):
    """Something outside the ledger that points at categories (budget lines, fund links, ...)."""

    def describe_use(self, category_id: int) -> str | None:
        """What uses the category (e.g. "a budget line"), or None when nothing does."""
        ...

    def reassign(self, user_id: int, source_id: int, target_id: int) -> None:
        """Point the references of ``source_id`` to ``target_id`` while merging categories.
        Raises ConflictError when they cannot move."""
        ...
