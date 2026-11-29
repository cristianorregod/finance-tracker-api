"""Budget use cases: settings, periods and lines. Every operation is scoped to the calling user.

A period is only saved when it gets lines of its own. Until then it inherits the lines of the
last saved period, so every period starts with the previous budget and reading never writes.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Protocol

from app.budgets.domain import (
    MAX_FIXED_RAMP_DAYS,
    MAX_START_DAY,
    BudgetLine,
    BudgetPeriodRepository,
    BudgetSettings,
    BudgetSettingsRepository,
    LineBehavior,
    Period,
    PeriodBudget,
    merge_lines,
    natural_period,
)
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock, local_today
from app.core.errors import DomainValidationError, NotFoundError
from app.currencies.domain import Currency, Money, get_currency
from app.identity.domain import User

LINE_NOT_FOUND_MESSAGE = "Budget line not found"
EXCLUSIVE_LINES_MESSAGE = (
    "A group has either a group line or lines for its categories in a period, never both"
)


@dataclass(frozen=True, slots=True)
class LineInput:
    """A budget line as clients send it (the amount as a decimal string in the base
    currency)."""

    category_id: int
    amount: str
    behavior: LineBehavior = LineBehavior.VARIABLE
    rollover: bool = False


class CategoryReader(Protocol):
    def list_for_user(self, user_id: int) -> list[Category]: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


def _validate_settings(settings: BudgetSettings) -> None:
    if not 1 <= settings.start_day <= MAX_START_DAY:
        raise DomainValidationError(f"start_day must be between 1 and {MAX_START_DAY}")
    if not 1 <= settings.fixed_ramp_days <= MAX_FIXED_RAMP_DAYS:
        raise DomainValidationError(f"fixed_ramp_days must be between 1 and {MAX_FIXED_RAMP_DAYS}")


def _check_exclusive(lines: Sequence[BudgetLine], categories: dict[int, Category]) -> None:
    ids = {line.category_id for line in lines}
    for line in lines:
        parent_id = categories[line.category_id].parent_id
        if parent_id is not None and parent_id in ids:
            raise DomainValidationError(EXCLUSIVE_LINES_MESSAGE)


class BudgetService:
    def __init__(
        self,
        *,
        settings: BudgetSettingsRepository,
        periods: BudgetPeriodRepository,
        categories: CategoryReader,
        users: UserReader,
        clock: Clock,
    ) -> None:
        self._settings = settings
        self._periods = periods
        self._categories = categories
        self._users = users
        self._clock = clock

    # --- Settings --------------------------------------------------------------------------

    def get_settings(self, user_id: int) -> BudgetSettings:
        return self._settings.get(user_id) or BudgetSettings()

    def update_settings(self, user_id: int, settings: BudgetSettings) -> BudgetSettings:
        """Change the settings. A new start day first saves the current period with its dates
        and lines, so it never changes; the next one runs until the day before the new start
        day (a transition period). Without any lines there is nothing to keep, and the new
        start day applies at once."""
        _validate_settings(settings)
        current = self.get_settings(user_id)
        if settings.start_day != current.start_day:
            budget = self.budget_on(user_id, self.today(user_id))
            if not budget.period.is_saved and budget.lines:
                self._save(user_id, budget.period, budget.lines)
        self._settings.save(user_id, settings, now=self._clock.now())
        return settings

    # --- Periods ---------------------------------------------------------------------------

    def today(self, user_id: int) -> date:
        return local_today(self._clock, self._user(user_id).timezone)

    def base_currency(self, user_id: int) -> Currency:
        return get_currency(self._user(user_id).base_currency)

    def period_on(self, user_id: int, on: date) -> Period:
        """The period containing ``on``: a saved one, or the one the start day gives, clipped
        so it never overlaps a saved period."""
        saved = self._periods.containing(user_id, on)
        if saved is not None:
            return saved
        starts_on, ends_on = natural_period(on, self.get_settings(user_id).start_day)
        previous = self._periods.last_ending_before(user_id, on)
        if previous is not None and previous.ends_on >= starts_on:
            starts_on = previous.ends_on + timedelta(days=1)
        following = self._periods.first_starting_after(user_id, on)
        if following is not None and following.starts_on <= ends_on:
            ends_on = following.starts_on - timedelta(days=1)
        return Period(starts_on=starts_on, ends_on=ends_on)

    def previous_period(self, user_id: int, period: Period) -> Period:
        return self.period_on(user_id, period.starts_on - timedelta(days=1))

    def budget_for(self, user_id: int, period: Period) -> PeriodBudget:
        """The lines that apply to ``period``: its own, or the inherited ones."""
        if period.id is not None:
            return PeriodBudget(
                period=period, lines=tuple(self._periods.lines(period.id)), inherited_from=None
            )
        source = self._periods.last_ending_before(user_id, period.starts_on)
        if source is None or source.id is None:
            return PeriodBudget(period=period, lines=(), inherited_from=None)
        return PeriodBudget(
            period=period, lines=tuple(self._periods.lines(source.id)), inherited_from=source
        )

    def budget_on(self, user_id: int, on: date) -> PeriodBudget:
        return self.budget_for(user_id, self.period_on(user_id, on))

    # --- Lines -----------------------------------------------------------------------------

    def replace_lines(
        self, user_id: int, starts_on: date, lines: Sequence[LineInput]
    ) -> PeriodBudget:
        """Make ``lines`` the budget of the period starting on ``starts_on`` ("Guardar
        montos"). An inherited period is saved."""
        budget = self._budget_starting(user_id, starts_on)
        categories = self._category_map(user_id)
        known = {line.category_id for line in budget.lines}
        validated = [self._line(user_id, item, categories, known) for item in lines]
        ids = [line.category_id for line in validated]
        if len(ids) != len(set(ids)):
            raise DomainValidationError("Each category can have only one line per period")
        _check_exclusive(validated, categories)
        return self._save(user_id, budget.period, validated)

    def put_line(
        self,
        user_id: int,
        starts_on: date,
        category_id: int,
        *,
        amount: str,
        behavior: LineBehavior | None = None,
        rollover: bool | None = None,
    ) -> PeriodBudget:
        """Create or change one line. Omitted fields keep the line's values (new lines are
        variable and without rollover). An inherited period is saved with its other lines."""
        budget = self._budget_starting(user_id, starts_on)
        categories = self._category_map(user_id)
        lines = {line.category_id: line for line in budget.lines}
        existing = lines.get(category_id)
        line = self._line(
            user_id,
            LineInput(
                category_id=category_id,
                amount=amount,
                behavior=behavior or (existing.behavior if existing else LineBehavior.VARIABLE),
                rollover=rollover if rollover is not None else bool(existing and existing.rollover),
            ),
            categories,
            set(lines),
        )
        if existing is None:
            # Only a new line can break the exclusivity of its group.
            parent_id = categories[category_id].parent_id
            children = {c.id for c in categories.values() if c.parent_id == category_id}
            if parent_id in lines or children & lines.keys():
                raise DomainValidationError(EXCLUSIVE_LINES_MESSAGE)
        lines[category_id] = line
        return self._save(user_id, budget.period, list(lines.values()))

    def delete_line(self, user_id: int, starts_on: date, category_id: int) -> PeriodBudget:
        budget = self._budget_starting(user_id, starts_on)
        remaining = [line for line in budget.lines if line.category_id != category_id]
        if len(remaining) == len(budget.lines):
            raise NotFoundError(LINE_NOT_FOUND_MESSAGE)
        return self._save(user_id, budget.period, remaining)

    # --- Helpers ---------------------------------------------------------------------------

    def _budget_starting(self, user_id: int, starts_on: date) -> PeriodBudget:
        period = self.period_on(user_id, starts_on)
        if period.starts_on != starts_on:
            raise DomainValidationError(
                f"{starts_on.isoformat()} is not the start of a budget period; "
                f"the period containing it starts on {period.starts_on.isoformat()}"
            )
        return self.budget_for(user_id, period)

    def _line(
        self,
        user_id: int,
        item: LineInput,
        categories: dict[int, Category],
        known: set[int],
    ) -> BudgetLine:
        category = categories.get(item.category_id)
        if category is None:
            raise NotFoundError("Category not found")
        if category.kind is not CategoryKind.EXPENSE:
            raise DomainValidationError("Budget lines need an expense category or group")
        # A line kept from an earlier period may point at a category archived since then.
        if category.is_archived and category.id not in known:
            raise DomainValidationError(f"Category {category.name!r} is archived")
        amount = Money.parse(item.amount, self.base_currency(user_id))
        if amount.amount <= 0:
            raise DomainValidationError("amount must be greater than zero")
        return BudgetLine(
            category_id=category.id,
            amount=amount.amount,
            behavior=item.behavior,
            rollover=item.rollover,
        )

    def _save(self, user_id: int, period: Period, lines: Sequence[BudgetLine]) -> PeriodBudget:
        now = self._clock.now()
        if period.id is None:
            period = self._periods.add(
                user_id, starts_on=period.starts_on, ends_on=period.ends_on, now=now
            )
        assert period.id is not None
        self._periods.save_lines(user_id, period.id, lines, now=now)
        return PeriodBudget(
            period=period, lines=tuple(self._periods.lines(period.id)), inherited_from=None
        )

    def _category_map(self, user_id: int) -> dict[int, Category]:
        return {category.id: category for category in self._categories.list_for_user(user_id)}

    def _user(self, user_id: int) -> User:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user


class BudgetCategoryReferences:
    """Categories' ``CategoryReferences`` port: budget lines point at categories."""

    def __init__(
        self, *, periods: BudgetPeriodRepository, categories: CategoryReader, clock: Clock
    ) -> None:
        self._periods = periods
        self._categories = categories
        self._clock = clock

    def describe_use(self, category_id: int) -> str | None:
        return "a budget line" if self._periods.category_in_use(category_id) else None

    def reassign(self, user_id: int, source_id: int, target_id: int) -> None:
        """Move the source's lines to the target in every saved period (adding up amounts) and
        keep each group with one kind of line."""
        parent_of = {
            category.id: category.parent_id for category in self._categories.list_for_user(user_id)
        }
        now = self._clock.now()
        for period_id in self._periods.saved_period_ids(user_id):
            lines = self._periods.lines(period_id)
            merged = merge_lines(lines, source_id, target_id, parent_of)
            if sorted(merged, key=_line_key) != sorted(lines, key=_line_key):
                self._periods.save_lines(user_id, period_id, merged, now=now)


def _line_key(line: BudgetLine) -> int:
    return line.category_id
