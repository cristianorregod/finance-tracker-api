"""HTTP adapter for categories."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field, model_validator

from app.budgets.infrastructure import SqlAlchemyBudgetPeriodRepository
from app.budgets.service import BudgetCategoryReferences
from app.categories.domain import Category, CategoryKind, CategoryNode
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.categories.service import CategoryInput, CategoryService
from app.core.api import ReferenceId, ResourceId
from app.core.db import SessionDep
from app.funds.infrastructure import SqlAlchemyFundLinkRepository
from app.funds.service import FundCategoryReferences
from app.identity.api import ClockDep, CurrentPrincipal, SessionPrincipal
from app.loans.infrastructure import SqlAlchemyLoanRepository
from app.loans.service import LoanCategoryReferences
from app.recurrences.infrastructure import SqlAlchemyRecurrenceRepository
from app.recurrences.service import RecurrenceCategoryReferences
from app.transactions.infrastructure import SqlAlchemyCategoryUsage

router = APIRouter(prefix="/v1/categories", tags=["categories"])

# Generous transport limits; the exact rules (and their messages) live in the service.
_TEXT_LIMIT = 200
_MAX_SORT_ORDER = 1_000_000


# --- Schemas -----------------------------------------------------------------------------


class CategoryResponse(BaseModel):
    id: int
    parent_id: int | None
    name: str
    kind: CategoryKind
    icon: str | None
    color: str | None
    sort_order: int
    is_archived: bool

    @classmethod
    def from_domain(cls, category: Category) -> "CategoryResponse":
        return cls(
            id=category.id,
            parent_id=category.parent_id,
            name=category.name,
            kind=category.kind,
            icon=category.icon,
            color=category.color,
            sort_order=category.sort_order,
            is_archived=category.is_archived,
        )


class CategoryGroupResponse(CategoryResponse):
    children: list[CategoryResponse]

    @classmethod
    def from_node(cls, node: CategoryNode) -> "CategoryGroupResponse":
        return cls(
            **CategoryResponse.from_domain(node.group).model_dump(),
            children=[CategoryResponse.from_domain(child) for child in node.children],
        )


class CreateCategoryRequest(BaseModel):
    name: str = Field(max_length=_TEXT_LIMIT)
    # Required for a group (no parent_id); a category inherits the kind of its group.
    kind: CategoryKind | None = None
    parent_id: ReferenceId | None = None
    icon: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    color: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    sort_order: int = Field(default=0, ge=0, le=_MAX_SORT_ORDER)


class UpdateCategoryRequest(BaseModel):
    """Partial update. ``parent_id: null`` turns a category into a group. The kind is fixed."""

    name: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    parent_id: ReferenceId | None = None
    icon: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    color: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    sort_order: int | None = Field(default=None, ge=0, le=_MAX_SORT_ORDER)

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> "UpdateCategoryRequest":
        for field in ("name", "sort_order"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)


class MergeCategoryRequest(BaseModel):
    target_id: ReferenceId


# --- Dependencies ------------------------------------------------------------------------


def get_category_service(session: SessionDep, clock: ClockDep) -> CategoryService:
    categories = SqlAlchemyCategoryRepository(session)
    return CategoryService(
        categories=categories,
        usage=SqlAlchemyCategoryUsage(session, clock),
        clock=clock,
        references=[
            BudgetCategoryReferences(
                periods=SqlAlchemyBudgetPeriodRepository(session),
                categories=categories,
                clock=clock,
            ),
            FundCategoryReferences(
                links=SqlAlchemyFundLinkRepository(session), categories=categories, clock=clock
            ),
            LoanCategoryReferences(loans=SqlAlchemyLoanRepository(session), clock=clock),
            RecurrenceCategoryReferences(
                recurrences=SqlAlchemyRecurrenceRepository(session), clock=clock
            ),
        ],
    )


CategoryServiceDep = Annotated[CategoryService, Depends(get_category_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=list[CategoryGroupResponse])
def list_categories(
    principal: CurrentPrincipal, categories: CategoryServiceDep, include_archived: bool = False
) -> list[CategoryGroupResponse]:
    tree = categories.list_tree(principal.user_id, include_archived=include_archived)
    return [CategoryGroupResponse.from_node(node) for node in tree]


@router.post("", response_model=CategoryResponse, status_code=status.HTTP_201_CREATED)
def create_category(
    payload: CreateCategoryRequest, principal: SessionPrincipal, categories: CategoryServiceDep
) -> CategoryResponse:
    category = categories.create_category(principal.user_id, CategoryInput(**payload.model_dump()))
    return CategoryResponse.from_domain(category)


@router.patch("/{category_id}", response_model=CategoryResponse)
def update_category(
    category_id: ResourceId,
    payload: UpdateCategoryRequest,
    principal: SessionPrincipal,
    categories: CategoryServiceDep,
) -> CategoryResponse:
    category = categories.update_category(principal.user_id, category_id, payload.changes())
    return CategoryResponse.from_domain(category)


@router.post("/{category_id}/archive", response_model=CategoryResponse)
def archive_category(
    category_id: ResourceId, principal: SessionPrincipal, categories: CategoryServiceDep
) -> CategoryResponse:
    category = categories.archive_category(principal.user_id, category_id)
    return CategoryResponse.from_domain(category)


@router.post("/{category_id}/unarchive", response_model=CategoryResponse)
def unarchive_category(
    category_id: ResourceId, principal: SessionPrincipal, categories: CategoryServiceDep
) -> CategoryResponse:
    category = categories.unarchive_category(principal.user_id, category_id)
    return CategoryResponse.from_domain(category)


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(
    category_id: ResourceId, principal: SessionPrincipal, categories: CategoryServiceDep
) -> Response:
    categories.delete_category(principal.user_id, category_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{category_id}/merge", response_model=CategoryResponse)
def merge_category(
    category_id: ResourceId,
    payload: MergeCategoryRequest,
    principal: SessionPrincipal,
    categories: CategoryServiceDep,
) -> CategoryResponse:
    target = categories.merge_category(principal.user_id, category_id, payload.target_id)
    return CategoryResponse.from_domain(target)
