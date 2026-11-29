"""Category use cases. Every operation is scoped to the calling user."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from app.categories.defaults import DEFAULT_CATEGORY_TREE
from app.categories.domain import (
    MAX_COLOR_LENGTH,
    MAX_ICON_LENGTH,
    MAX_NAME_LENGTH,
    Category,
    CategoryKind,
    CategoryNode,
    CategoryReferences,
    CategoryRepository,
    CategoryUsage,
    CategoryValues,
)
from app.core.clock import Clock
from app.core.errors import ConflictError, DomainValidationError, NotFoundError

CATEGORY_NOT_FOUND_MESSAGE = "Category not found"
DUPLICATE_NAME_MESSAGE = "A category with this name already exists in this group"
KIND_MISMATCH_MESSAGE = "A category must have the same kind as its group"


@dataclass(frozen=True, slots=True)
class CategoryInput:
    """Category attributes as clients send them. Without ``parent_id`` it is a group."""

    name: str
    # Required for groups; a category inherits the kind of its group.
    kind: CategoryKind | None = None
    parent_id: int | None = None
    icon: str | None = None
    color: str | None = None
    sort_order: int = 0


def _optional_text(value: str | None, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_length:
        raise DomainValidationError(f"{field} must be at most {max_length} characters")
    return value or None


def _validate(data: CategoryInput, *, kind: CategoryKind) -> CategoryValues:
    name = data.name.strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise DomainValidationError(f"Name must be between 1 and {MAX_NAME_LENGTH} characters")
    if data.sort_order < 0:
        raise DomainValidationError("sort_order must not be negative")
    return CategoryValues(
        parent_id=data.parent_id,
        name=name,
        kind=kind,
        icon=_optional_text(data.icon, "icon", MAX_ICON_LENGTH),
        color=_optional_text(data.color, "color", MAX_COLOR_LENGTH),
        sort_order=data.sort_order,
    )


def _input_from(category: Category) -> CategoryInput:
    return CategoryInput(
        name=category.name,
        kind=category.kind,
        parent_id=category.parent_id,
        icon=category.icon,
        color=category.color,
        sort_order=category.sort_order,
    )


def create_default_tree(categories: CategoryRepository, user_id: int, now: datetime) -> int:
    """Create the default tree for a user without categories. Returns how many categories were
    created: 0 when the user already has some, so it is safe to run repeatedly."""
    if categories.has_any(user_id):
        return 0
    created = 0
    for group_order, default in enumerate(DEFAULT_CATEGORY_TREE):
        group = categories.add(
            user_id=user_id,
            values=CategoryValues(
                parent_id=None,
                name=default.name,
                kind=default.kind,
                icon=None,
                color=None,
                sort_order=group_order,
            ),
            now=now,
        )
        created += 1
        for child_order, child_name in enumerate(default.children):
            categories.add(
                user_id=user_id,
                values=CategoryValues(
                    parent_id=group.id,
                    name=child_name,
                    kind=default.kind,
                    icon=None,
                    color=None,
                    sort_order=child_order,
                ),
                now=now,
            )
            created += 1
    return created


class CategoryService:
    def __init__(
        self,
        *,
        categories: CategoryRepository,
        usage: CategoryUsage,
        clock: Clock,
        references: Sequence[CategoryReferences] = (),
    ) -> None:
        self._categories = categories
        self._usage = usage
        self._clock = clock
        # Planning records that point at categories: they block deletes and follow merges.
        self._references = references

    def list_tree(self, user_id: int, *, include_archived: bool = False) -> list[CategoryNode]:
        """Groups with their categories. Hiding an archived group also hides its categories."""
        visible = [
            category
            for category in self._categories.list_for_user(user_id)
            if include_archived or not category.is_archived
        ]
        children: defaultdict[int, list[Category]] = defaultdict(list)
        for category in visible:
            if category.parent_id is not None:
                children[category.parent_id].append(category)
        return [
            CategoryNode(group=category, children=tuple(children[category.id]))
            for category in visible
            if category.is_group
        ]

    def get_category(self, user_id: int, category_id: int) -> Category:
        category = self._categories.get(user_id, category_id)
        if category is None:
            raise NotFoundError(CATEGORY_NOT_FOUND_MESSAGE)
        return category

    def create_category(self, user_id: int, data: CategoryInput) -> Category:
        if data.parent_id is None:
            if data.kind is None:
                raise DomainValidationError("kind is required for a group")
            kind = data.kind
        else:
            parent = self._parent_group(user_id, data.parent_id)
            if data.kind is not None and data.kind != parent.kind:
                raise DomainValidationError(KIND_MISMATCH_MESSAGE)
            kind = parent.kind

        values = _validate(data, kind=kind)
        if self._categories.name_taken(user_id, values.parent_id, values.name):
            raise ConflictError(DUPLICATE_NAME_MESSAGE)
        return self._categories.add(user_id=user_id, values=values, now=self._clock.now())

    def update_category(
        self, user_id: int, category_id: int, changes: Mapping[str, Any]
    ) -> Category:
        """Apply a partial update (name, parent_id, icon, color, sort_order). The kind never
        changes: it would invalidate the category's movements."""
        category = self.get_category(user_id, category_id)
        data = replace(_input_from(category), **changes)

        if data.parent_id != category.parent_id and data.parent_id is not None:
            if data.parent_id == category.id:
                raise DomainValidationError("A category cannot be its own group")
            parent = self._parent_group(user_id, data.parent_id)
            if parent.kind != category.kind:
                raise DomainValidationError(KIND_MISMATCH_MESSAGE)
            if self._categories.children_of(category.id):
                raise DomainValidationError("A group with categories cannot be nested")

        values = _validate(data, kind=category.kind)
        if self._categories.name_taken(
            user_id, values.parent_id, values.name, exclude_id=category.id
        ):
            raise ConflictError(DUPLICATE_NAME_MESSAGE)
        return self._categories.update(category.id, values=values, now=self._clock.now())

    def archive_category(self, user_id: int, category_id: int) -> Category:
        """Archive a category; archiving a group also archives its categories."""
        category = self.get_category(user_id, category_id)
        self._categories.set_archived(
            self._with_children(category), archived=True, now=self._clock.now()
        )
        return self.get_category(user_id, category_id)

    def unarchive_category(self, user_id: int, category_id: int) -> Category:
        """Restore a category; restoring a group also restores its categories."""
        category = self.get_category(user_id, category_id)
        if category.parent_id is not None:
            parent = self.get_category(user_id, category.parent_id)
            if parent.is_archived:
                raise ConflictError("Unarchive the group of this category first")
        self._categories.set_archived(
            self._with_children(category), archived=False, now=self._clock.now()
        )
        return self.get_category(user_id, category_id)

    def delete_category(self, user_id: int, category_id: int) -> None:
        category = self.get_category(user_id, category_id)
        if self._categories.children_of(category.id):
            raise ConflictError("A group with categories cannot be deleted")
        if self._usage.is_in_use(category.id):
            raise ConflictError(
                "A category used by movements cannot be deleted; archive or merge it instead"
            )
        for references in self._references:
            use = references.describe_use(category.id)
            if use is not None:
                raise ConflictError(
                    f"A category used by {use} cannot be deleted; archive or merge it instead"
                )
        self._categories.delete(category.id)

    def merge_category(self, user_id: int, source_id: int, target_id: int) -> Category:
        """Move the movements (and, for a group, the categories) of ``source_id`` to
        ``target_id``, together with the planning records that point at it, and archive the
        source. Returns the target."""
        source = self.get_category(user_id, source_id)
        target = self._categories.get(user_id, target_id)
        if target is None:
            raise NotFoundError("Target category not found")
        if source.id == target.id:
            raise DomainValidationError("A category cannot be merged into itself")
        if source.kind != target.kind:
            raise DomainValidationError("Only categories of the same kind can be merged")
        if target.is_archived:
            raise DomainValidationError("Cannot merge into an archived category")
        if target.parent_id == source.id:
            raise DomainValidationError("A group cannot be merged into one of its own categories")

        now = self._clock.now()
        children = self._categories.children_of(source.id)
        if children:
            if not target.is_group:
                raise DomainValidationError(
                    "A group with categories can only be merged into another group"
                )
            clashes = [
                child.name
                for child in children
                if self._categories.name_taken(user_id, target.id, child.name)
            ]
            if clashes:
                raise ConflictError(
                    f"The target group already has categories named: {', '.join(clashes)}"
                )
            self._categories.move_children(source.id, target.id, now=now)

        self._usage.reassign_movements(source.id, target.id)
        for references in self._references:
            references.reassign(user_id, source.id, target.id)
        self._categories.set_archived([source.id], archived=True, now=now)
        return target

    def _parent_group(self, user_id: int, parent_id: int) -> Category:
        parent = self._categories.get(user_id, parent_id)
        if parent is None:
            raise NotFoundError("Parent category not found")
        if not parent.is_group:
            raise DomainValidationError("Categories can only be nested one level deep")
        if parent.is_archived:
            raise DomainValidationError("Cannot add categories to an archived group")
        return parent

    def _with_children(self, category: Category) -> list[int]:
        ids = [category.id]
        if category.is_group:
            ids.extend(child.id for child in self._categories.children_of(category.id))
        return ids


class DefaultCategoriesProvisioner:
    """Identity's ``UserProvisioner``: every new user starts with the default category tree."""

    def __init__(self, *, categories: CategoryRepository, clock: Clock) -> None:
        self._categories = categories
        self._clock = clock

    def provision(self, user_id: int) -> None:
        create_default_tree(self._categories, user_id, self._clock.now())
