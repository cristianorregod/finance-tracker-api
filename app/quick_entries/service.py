"""Quick-entry use cases: understand a one-line entry, record it, and replay retries.

See docs/design/phase-4-capture.md (sections 5 to 8) for the contract and the rules.
"""

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from app.accounts.domain import Account, AccountType
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock
from app.core.errors import DomainValidationError, NotFoundError
from app.core.text import fold
from app.currencies.domain import Currency, get_currency
from app.identity.domain import User
from app.quick_entries.domain import (
    IdempotencyStore,
    QuickEntryHistory,
    QuickEntryPlan,
    QuickEntryRequest,
    StoredResponse,
)
from app.quick_entries.parser import (
    FALLBACK_CATEGORY_NAME,
    AccountMatch,
    CategoryMatch,
    category_for_text,
    description_from,
    find_account,
    find_amount_text,
    find_category_by_name,
    is_amount_word,
    parse_amount,
    selectable_categories,
)
from app.transactions.domain import (
    MAX_DESCRIPTION_LENGTH,
    MAX_PAYEE_LENGTH,
    Transaction,
    TransactionKind,
    TransactionSource,
)
from app.transactions.service import TransactionInput, TransactionService

# Spanish on purpose: Siri reads these messages back to the user.
NO_AMOUNT_MESSAGE = "No encontré el monto. Prueba con algo como «45k almuerzo visa»."
NO_ACCOUNTS_MESSAGE = "No tienes cuentas activas. Crea una en la app."
NO_FALLBACK_CATEGORY_MESSAGE = (
    "No reconocí la categoría y no existe «Otros gastos». Créala en la app o usa una palabra "
    "clave como «almuerzo»."
)
IDEMPOTENCY_MISMATCH_MESSAGE = "This Idempotency-Key was already used with a different request"

# How many recent movements the history-based category looks at.
HISTORY_SIZE = 500
# How many recent movements are searched for the most recently used account.
RECENT_ACCOUNTS = 20
IDEMPOTENCY_TTL = timedelta(hours=24)


class AccountLister(Protocol):
    def list(self, user_id: int, *, include_archived: bool) -> list[Account]: ...


class CategoryLister(Protocol):
    def list_for_user(self, user_id: int) -> list[Category]: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


class QuickEntryService:
    def __init__(
        self,
        *,
        accounts: AccountLister,
        categories: CategoryLister,
        history: QuickEntryHistory,
        transactions: TransactionService,
        users: UserReader,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._categories = categories
        self._history = history
        self._transactions = transactions
        self._users = users
        self._clock = clock

    def plan(self, user_id: int, request: QuickEntryRequest) -> QuickEntryPlan:
        """Understand the entry without recording anything (also backs the preview)."""
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        accounts = self._accounts.list(user_id, include_archived=False)
        if not accounts:
            raise DomainValidationError(NO_ACCOUNTS_MESSAGE)
        categories = self._categories.list_for_user(user_id)
        occurred_on = request.occurred_on or self._today(user)
        if request.text is not None:
            return self._plan_text(user, request.text, occurred_on, accounts, categories)
        return self._plan_purchase(user, request, occurred_on, accounts, categories)

    def base_currency(self, user_id: int) -> Currency:
        return self._transactions.base_currency(user_id)

    def create(
        self, user_id: int, request: QuickEntryRequest
    ) -> tuple[QuickEntryPlan, Transaction]:
        plan = self.plan(user_id, request)
        transaction = self._transactions.create_transaction(
            user_id,
            TransactionInput(
                kind=plan.kind,
                amount=plan.amount.to_decimal_string(),
                description=plan.description,
                occurred_on=plan.occurred_on,
                account_id=plan.account.id,
                category_id=plan.category.id,
                payee=plan.payee,
            ),
            source=TransactionSource.QUICK_ENTRY,
        )
        return plan, transaction

    # --- Forms ----------------------------------------------------------------------------

    def _plan_text(
        self,
        user: User,
        text: str,
        occurred_on: date,
        accounts: Sequence[Account],
        categories: Sequence[Category],
    ) -> QuickEntryPlan:
        tokens = text.split()
        found = find_account(tokens, accounts)
        rest = [
            token for index, token in enumerate(tokens) if not found or index not in found.tokens
        ]
        amount_text = find_amount_text(" ".join(rest))
        if amount_text is None:
            raise DomainValidationError(NO_AMOUNT_MESSAGE)
        rest = [token for token in rest if not is_amount_word(token)]
        description = description_from(rest)

        options = selectable_categories(categories, (CategoryKind.EXPENSE, CategoryKind.INCOME))
        category, category_match = self._categorize(user.id, " ".join(rest), description, options)
        kind = (
            TransactionKind.INCOME
            if category.kind is CategoryKind.INCOME
            else TransactionKind.EXPENSE
        )
        if found is not None:
            account, account_match = found.account, found.match
        else:
            account = self._default_account(user, kind, accounts)
            account_match = AccountMatch.DEFAULT

        amount = parse_amount(amount_text, get_currency(account.currency))
        if amount is None:
            raise DomainValidationError(NO_AMOUNT_MESSAGE)
        return QuickEntryPlan(
            kind=kind,
            amount=amount,
            occurred_on=occurred_on,
            description=(description or category.name)[:MAX_DESCRIPTION_LENGTH],
            payee=None,
            account=account,
            account_match=account_match,
            category=category,
            category_match=category_match,
        )

    def _plan_purchase(
        self,
        user: User,
        request: QuickEntryRequest,
        occurred_on: date,
        accounts: Sequence[Account],
        categories: Sequence[Category],
    ) -> QuickEntryPlan:
        """An Apple Pay purchase: always an expense, the account found by the card name."""
        merchant = (request.merchant or "").strip()
        card_tokens = (request.card or "").split()
        found = find_account(card_tokens, accounts) if card_tokens else None
        options = selectable_categories(categories, (CategoryKind.EXPENSE,))
        category, category_match = self._categorize(user.id, merchant, merchant, options)
        if found is not None:
            account, account_match = found.account, found.match
        else:
            account = self._default_account(user, TransactionKind.EXPENSE, accounts)
            account_match = AccountMatch.DEFAULT

        amount = parse_amount(
            request.amount or "", get_currency(account.currency), allow_comma_grouping=True
        )
        if amount is None:
            raise DomainValidationError(NO_AMOUNT_MESSAGE)
        return QuickEntryPlan(
            kind=TransactionKind.EXPENSE,
            amount=amount,
            occurred_on=occurred_on,
            description=(merchant or category.name)[:MAX_DESCRIPTION_LENGTH],
            payee=merchant[:MAX_PAYEE_LENGTH] or None,
            account=account,
            account_match=account_match,
            category=category,
            category_match=category_match,
        )

    # --- Rules ----------------------------------------------------------------------------

    def _categorize(
        self, user_id: int, text: str, history_key: str, options: Sequence[Category]
    ) -> tuple[Category, CategoryMatch]:
        """Keyword or category name in the text, then history, then "Otros gastos"."""
        found = category_for_text(text, options)
        if found is not None:
            return found
        from_history = self._category_from_history(user_id, history_key, options)
        if from_history is not None:
            return from_history, CategoryMatch.HISTORY
        expense_options = [option for option in options if option.kind is CategoryKind.EXPENSE]
        fallback = find_category_by_name(expense_options, FALLBACK_CATEGORY_NAME)
        if fallback is None:
            raise DomainValidationError(NO_FALLBACK_CATEGORY_MESSAGE)
        return fallback, CategoryMatch.FALLBACK

    def _category_from_history(
        self, user_id: int, key: str, options: Sequence[Category]
    ) -> Category | None:
        """The category used most often with this description or merchant (ties: the most
        recent one)."""
        key = fold(key)
        if not key:
            return None
        usable = {option.id: option for option in options}
        uses: dict[int, int] = {}
        first_seen: dict[int, int] = {}
        for position, entry in enumerate(
            self._history.recent_categorized(user_id, limit=HISTORY_SIZE)
        ):
            if entry.category_id not in usable:
                continue
            if fold(entry.description) == key or (
                entry.payee is not None and fold(entry.payee) == key
            ):
                uses[entry.category_id] = uses.get(entry.category_id, 0) + 1
                first_seen.setdefault(entry.category_id, position)
        if not uses:
            return None
        best = max(uses, key=lambda category_id: (uses[category_id], -first_seen[category_id]))
        return usable[best]

    def _default_account(
        self, user: User, kind: TransactionKind, accounts: Sequence[Account]
    ) -> Account:
        """The account of the latest movement of the same kind; else a sensible first choice.
        Income never defaults to a credit card (unless there is nothing else)."""
        candidates = [
            account
            for account in accounts
            if not (kind is TransactionKind.INCOME and account.type is AccountType.CREDIT_CARD)
        ] or list(accounts)
        by_id = {account.id: account for account in candidates}
        for account_id in self._history.recent_account_ids(user.id, kind, limit=RECENT_ACCOUNTS):
            if account_id in by_id:
                return by_id[account_id]
        if kind is TransactionKind.INCOME:
            return next(
                (
                    account
                    for account in candidates
                    if account.type is AccountType.CHECKING
                    and account.currency == user.base_currency
                ),
                candidates[0],
            )
        return candidates[0]

    def _today(self, user: User) -> date:
        return self._clock.now().astimezone(ZoneInfo(user.timezone)).date()


class IdempotencyService:
    """Stores the response of a write under the client's ``Idempotency-Key`` for 24 hours,
    so a retried request gets the same response instead of a duplicate."""

    def __init__(
        self, *, store: IdempotencyStore, clock: Clock, ttl: timedelta = IDEMPOTENCY_TTL
    ) -> None:
        self._store = store
        self._clock = clock
        self._ttl = ttl

    def replay(
        self, user_id: int, scope: str, key: str, request_hash: str
    ) -> StoredResponse | None:
        """The stored response for a repeated request, or None for a new one. Reusing a key
        with a different request is an error."""
        stored = self._store.get(user_id, scope, key)
        if stored is None or stored.expires_at <= self._clock.now():
            return None
        if stored.request_hash != request_hash:
            raise DomainValidationError(IDEMPOTENCY_MISMATCH_MESSAGE)
        return stored

    def remember(
        self, user_id: int, scope: str, key: str, request_hash: str, *, status_code: int, body: str
    ) -> None:
        """Store the response in the same unit of work as the write it describes."""
        now = self._clock.now()
        self._store.delete_expired(now)
        self._store.add(
            user_id=user_id,
            scope=scope,
            key=key,
            request_hash=request_hash,
            status_code=status_code,
            body=body,
            expires_at=now + self._ttl,
            now=now,
        )
