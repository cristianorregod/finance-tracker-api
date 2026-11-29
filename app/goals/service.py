"""Goal use cases. Every operation is scoped to the calling user; goals never touch the ledger."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Protocol

from app.accounts.domain import Account, AccountKind
from app.budgets.domain import Period
from app.core.clock import Clock
from app.core.errors import ConflictError, DomainValidationError, NotFoundError
from app.currencies.domain import Currency, Money, get_currency
from app.goals.domain import (
    MAX_NAME_LENGTH,
    Goal,
    GoalRepository,
    GoalState,
    GoalValues,
    TransferReader,
    goal_state,
    months_left,
    progress_percent,
    suggested_contribution,
)
from app.reports.domain import AccountBalance

GOAL_NOT_FOUND_MESSAGE = "Goal not found"
ONE_GOAL_PER_ACCOUNT_MESSAGE = "This account already has an active goal"


class AccountReader(Protocol):
    def get(self, user_id: int, account_id: int) -> Account | None: ...

    def list(self, user_id: int, *, include_archived: bool) -> list[Account]: ...


class BalanceReader(Protocol):
    def account_balances(
        self, user_id: int, accounts: Sequence[Account]
    ) -> dict[int, AccountBalance]:
        """Balances, valued in the base currency with the most recent rate."""
        ...

    def base_currency(self, user_id: int) -> Currency: ...


class PeriodCalendar(Protocol):
    def today(self, user_id: int) -> date: ...

    def period_on(self, user_id: int, on: date) -> Period: ...


@dataclass(frozen=True, slots=True)
class GoalInput:
    """Goal attributes as clients send them (the target as a decimal string in the currency of
    the account)."""

    name: str
    account_id: int
    target_amount: str
    target_date: date | None = None


@dataclass(frozen=True, slots=True)
class GoalProgress:
    goal: Goal
    account: Account
    # The account balance, in its currency.
    saved: int
    progress_percent: int
    remaining: int
    # Without a target date there is no suggestion.
    months_left: int | None
    suggested_monthly: int | None
    # Net transfers into the account during the current budget period.
    contributed: int
    state: GoalState

    @property
    def currency(self) -> Currency:
        return get_currency(self.account.currency)


@dataclass(frozen=True, slots=True)
class GoalList:
    currency: Currency
    period: Period
    # Active goals' savings valued like net worth (most recent rate); None while a currency
    # has no rate.
    total_saved: Money | None
    goals: tuple[GoalProgress, ...]


class GoalService:
    def __init__(
        self,
        *,
        goals: GoalRepository,
        accounts: AccountReader,
        balances: BalanceReader,
        transfers: TransferReader,
        calendar: PeriodCalendar,
        clock: Clock,
    ) -> None:
        self._goals = goals
        self._accounts = accounts
        self._balances = balances
        self._transfers = transfers
        self._calendar = calendar
        self._clock = clock

    def list_goals(self, user_id: int, *, include_archived: bool = False) -> GoalList:
        goals = self._goals.list(user_id, include_archived=include_archived)
        period = self._calendar.period_on(user_id, self._calendar.today(user_id))
        progress = self._progress(user_id, goals, period)
        base = self._balances.base_currency(user_id)
        values = [item.base_value for item in progress if not item.progress.goal.is_archived]
        total = (
            Money(sum(value.amount for value in values if value is not None), base)
            if all(value is not None for value in values)
            else None
        )
        return GoalList(
            currency=base,
            period=period,
            total_saved=total,
            goals=tuple(item.progress for item in progress),
        )

    def get_progress(self, user_id: int, goal_id: int) -> GoalProgress:
        goal = self._goal(user_id, goal_id)
        period = self._calendar.period_on(user_id, self._calendar.today(user_id))
        return self._progress(user_id, [goal], period)[0].progress

    def create_goal(self, user_id: int, data: GoalInput) -> GoalProgress:
        values = self._validate(user_id, data, current=None)
        goal = self._goals.add(user_id, values, now=self._clock.now())
        return self.get_progress(user_id, goal.id)

    def update_goal(self, user_id: int, goal_id: int, changes: Mapping[str, Any]) -> GoalProgress:
        """Apply a partial update (``name``, ``account_id``, ``target_amount``,
        ``target_date``)."""
        goal = self._goal(user_id, goal_id)
        account = self._account(user_id, goal.account_id)
        current = GoalInput(
            name=goal.name,
            account_id=goal.account_id,
            target_amount=Money(
                goal.target_amount, get_currency(account.currency)
            ).to_decimal_string(),
            target_date=goal.target_date,
        )
        data = replace(current, **changes)
        values = self._validate(user_id, data, current=goal)
        self._goals.update(goal.id, values, now=self._clock.now())
        return self.get_progress(user_id, goal.id)

    def archive_goal(self, user_id: int, goal_id: int) -> GoalProgress:
        goal = self._goal(user_id, goal_id)
        if not goal.is_archived:
            self._goals.archive(goal.id, now=self._clock.now())
        return self.get_progress(user_id, goal.id)

    def delete_goal(self, user_id: int, goal_id: int) -> None:
        self._goals.delete(self._goal(user_id, goal_id).id)

    # --- Helpers ---------------------------------------------------------------------------

    def _validate(self, user_id: int, data: GoalInput, *, current: Goal | None) -> GoalValues:
        name = data.name.strip()
        if not name or len(name) > MAX_NAME_LENGTH:
            raise DomainValidationError(f"Name must be between 1 and {MAX_NAME_LENGTH} characters")
        account = self._account(user_id, data.account_id)
        if account.kind is not AccountKind.ASSET:
            raise DomainValidationError("A goal needs an asset account that holds the savings")
        moved = current is None or current.account_id != account.id
        if moved and account.is_archived:
            raise DomainValidationError(f"Account {account.name!r} is archived")
        target = Money.parse(data.target_amount, get_currency(account.currency))
        if target.amount <= 0:
            raise DomainValidationError("target_amount must be greater than zero")
        if current is None or not current.is_archived:
            other = self._goals.active_for_account(account.id)
            if other is not None and (current is None or other.id != current.id):
                raise ConflictError(ONE_GOAL_PER_ACCOUNT_MESSAGE)
        return GoalValues(
            name=name,
            account_id=account.id,
            target_amount=target.amount,
            target_date=data.target_date,
        )

    def _progress(
        self, user_id: int, goals: Sequence[Goal], period: Period
    ) -> list["_ValuedProgress"]:
        if not goals:
            return []
        accounts = {a.id: a for a in self._accounts.list(user_id, include_archived=True)}
        used = [accounts[goal.account_id] for goal in goals]
        balances = self._balances.account_balances(user_id, used)
        contributed = self._transfers.net_transfers(
            [account.id for account in used], period.starts_on, period.ends_on
        )
        today = self._calendar.today(user_id)
        result = []
        for goal in goals:
            account = accounts[goal.account_id]
            balance = balances[account.id]
            saved = balance.balance.amount
            remaining = max(0, goal.target_amount - saved)
            months = months_left(today, goal.target_date) if goal.target_date else None
            unit = 10 ** get_currency(account.currency).exponent
            result.append(
                _ValuedProgress(
                    progress=GoalProgress(
                        goal=goal,
                        account=account,
                        saved=saved,
                        progress_percent=progress_percent(saved, goal.target_amount),
                        remaining=remaining,
                        months_left=months,
                        suggested_monthly=(
                            suggested_contribution(remaining, months, unit)
                            if months is not None
                            else None
                        ),
                        contributed=contributed.get(account.id, 0),
                        state=goal_state(saved, goal.target_amount, goal.target_date, today),
                    ),
                    base_value=balance.balance_base,
                )
            )
        return result

    def _goal(self, user_id: int, goal_id: int) -> Goal:
        goal = self._goals.get(user_id, goal_id)
        if goal is None:
            raise NotFoundError(GOAL_NOT_FOUND_MESSAGE)
        return goal

    def _account(self, user_id: int, account_id: int) -> Account:
        account = self._accounts.get(user_id, account_id)
        if account is None:
            raise NotFoundError("Account not found")
        return account


@dataclass(frozen=True, slots=True)
class _ValuedProgress:
    progress: GoalProgress
    base_value: Money | None


class GoalAccountReferences:
    """Accounts' ``AccountReferences`` port: goals point at accounts."""

    def __init__(self, goals: GoalRepository) -> None:
        self._goals = goals

    def describe_use(self, account_id: int) -> str | None:
        return "a goal" if self._goals.account_in_use(account_id) else None
