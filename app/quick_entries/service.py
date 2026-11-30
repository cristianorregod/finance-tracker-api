"""Quick-entry use cases: understand a one-line entry, record it, and replay retries.

See docs/design/phase-4-capture.md (sections 5 to 8) for the contract and the rules.
"""

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Protocol
from zoneinfo import ZoneInfo

from app.accounts.domain import Account, AccountType
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock
from app.core.errors import DomainValidationError, NotFoundError
from app.core.text import fold
from app.currencies.domain import (
    RATE_QUOTE_CURRENCY,
    USD,
    Currency,
    ExchangeRate,
    Money,
    get_currency,
)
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
    FoundAmount,
    TransferAccounts,
    TransferStrength,
    TransferWords,
    category_for_text,
    description_from,
    find_account,
    find_amounts,
    find_category_by_name,
    find_transfer_accounts,
    find_transfer_words,
    is_amount_word,
    is_received_word,
    mentions_dollars,
    parse_amount,
    round_to_input,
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
TRANSFER_ACCOUNTS_MESSAGE = (
    "No identifiqué las dos cuentas de la transferencia. Prueba con «20 mil de nómina a ahorros»."
)
NO_RATE_MESSAGE = (
    "No hay TRM para esa fecha. Dime cuánto recibiste, por ejemplo «… recibí 480 dólares»."
)
RECEIVED_AMOUNT_MESSAGE = (
    "No pude calcular cuánto recibiste. Dímelo, por ejemplo «… recibí 480 dólares»."
)
CURRENCY_MISMATCH_MESSAGE = "La cuenta {account} es en {currency}; dime el monto en {currency}."
_CURRENCY_NAMES = {"COP": "pesos", "USD": "dólares"}
IDEMPOTENCY_MISMATCH_MESSAGE = "This Idempotency-Key was already used with a different request"
# Digits kept while estimating a converted amount, far more than any amount times any rate
# needs, so only the final rounding matters.
_ESTIMATE_PRECISION = 60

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


class RateFinder(Protocol):
    def find_rate(self, currency: str, on: date) -> ExchangeRate | None: ...


class QuickEntryService:
    def __init__(
        self,
        *,
        accounts: AccountLister,
        categories: CategoryLister,
        history: QuickEntryHistory,
        transactions: TransactionService,
        users: UserReader,
        rates: RateFinder,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._categories = categories
        self._history = history
        self._transactions = transactions
        self._users = users
        self._rates = rates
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
            user_id, _transaction_input(plan), source=TransactionSource.QUICK_ENTRY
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
        transfer_words = find_transfer_words(tokens)
        if transfer_words is not None:
            pair = find_transfer_accounts(tokens, accounts, skip=transfer_words.tokens)
            if pair is not None:
                return self._plan_transfer(tokens, transfer_words, pair, occurred_on)
            if transfer_words.strength is TransferStrength.STRONG:
                raise DomainValidationError(TRANSFER_ACCOUNTS_MESSAGE)
            # A weak word ("pasé por el super…") without two accounts is an ordinary entry.

        found = find_account(tokens, accounts)
        rest = [
            token for index, token in enumerate(tokens) if not found or index not in found.tokens
        ]
        amounts = find_amounts(" ".join(rest))
        if not amounts:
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
            currency = amounts[0].currency or (
                USD.code if mentions_dollars(text) else user.base_currency
            )
            account = self._default_account(user, kind, accounts, currency)
            account_match = AccountMatch.DEFAULT

        amount = _amount_in(amounts[0], account, NO_AMOUNT_MESSAGE)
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
        tag = next((amount.currency for amount in find_amounts(request.amount or "")), None)
        if found is not None:
            account, account_match = found.account, found.match
        else:
            hint = f"{request.amount or ''} {request.card or ''}"
            currency = tag or (USD.code if mentions_dollars(hint) else user.base_currency)
            account = self._default_account(user, TransactionKind.EXPENSE, accounts, currency)
            account_match = AccountMatch.DEFAULT

        _check_currency(tag, account)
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

    def _plan_transfer(
        self,
        tokens: Sequence[str],
        transfer_words: TransferWords,
        pair: TransferAccounts,
        occurred_on: date,
    ) -> QuickEntryPlan:
        """A transfer between two named accounts. The first amount leaves the source account,
        unless it is tagged with the destination's currency ("100 dólares de nómina a
        inversión usd"): then it is what arrives. When the currencies differ, a second amount
        is the other side; without one, that side is estimated with the day's rate."""
        source, destination = pair.source.account, pair.destination.account
        account_tokens = pair.source.tokens | pair.destination.tokens
        rest = [token for index, token in enumerate(tokens) if index not in account_tokens]
        amounts = find_amounts(" ".join(rest))
        if not amounts:
            raise DomainValidationError(NO_AMOUNT_MESSAGE)
        first, second = amounts[0], next(iter(amounts[1:]), None)

        amount_estimated = to_amount_estimated = False
        if source.currency != destination.currency and first.currency == destination.currency:
            to_amount = _amount_in(first, destination, NO_AMOUNT_MESSAGE)
            if second is not None:
                amount = _amount_in(second, source, NO_AMOUNT_MESSAGE)
            else:
                amount = self._estimate(to_amount, get_currency(source.currency), occurred_on)
                amount_estimated = True
        else:
            amount = _amount_in(first, source, NO_AMOUNT_MESSAGE)
            if source.currency == destination.currency:
                # Any other number is ignored: both legs of the ledger carry the same amount.
                to_amount = amount
            elif second is not None:
                to_amount = _amount_in(second, destination, RECEIVED_AMOUNT_MESSAGE)
            else:
                to_amount = self._estimate(amount, get_currency(destination.currency), occurred_on)
                to_amount_estimated = True

        used = account_tokens | pair.markers | transfer_words.tokens
        kept = [
            token
            for index, token in enumerate(tokens)
            if index not in used and not is_amount_word(token) and not is_received_word(token)
        ]
        description = description_from(kept) or f"Transferencia a {destination.name}"
        return QuickEntryPlan(
            kind=TransactionKind.TRANSFER,
            amount=amount,
            occurred_on=occurred_on,
            description=description[:MAX_DESCRIPTION_LENGTH],
            payee=None,
            account=source,
            account_match=pair.source.match,
            to_account=destination,
            to_amount=to_amount,
            amount_estimated=amount_estimated,
            to_amount_estimated=to_amount_estimated,
        )

    # --- Rules ----------------------------------------------------------------------------

    def _estimate(self, amount: Money, target: Currency, on: date) -> Money:
        """``amount`` in ``target`` with the rates valid on ``on``, rounded half up to whole
        pesos or cents."""
        with localcontext() as context:
            context.prec = _ESTIMATE_PRECISION
            value = Decimal(amount.amount).scaleb(-amount.currency.exponent)
            value = value * self._rate(amount.currency, on) / self._rate(target, on)
            estimate = round_to_input(value, target)
        if estimate.amount <= 0:
            raise DomainValidationError(RECEIVED_AMOUNT_MESSAGE)
        return estimate

    def _rate(self, currency: Currency, on: date) -> Decimal:
        """How many units of the quote currency (COP) one unit of ``currency`` is worth."""
        if currency == RATE_QUOTE_CURRENCY:
            return Decimal(1)
        rate = self._rates.find_rate(currency.code, on)
        if rate is None:
            raise DomainValidationError(NO_RATE_MESSAGE)
        return rate.rate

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
        self, user: User, kind: TransactionKind, accounts: Sequence[Account], currency: str
    ) -> Account:
        """Among the accounts in ``currency`` (all of them if none uses it): the account of the
        latest movement of the same kind; else a sensible first choice. Income never defaults
        to a credit card (unless there is nothing else)."""
        in_currency = [account for account in accounts if account.currency == currency]
        pool = in_currency or list(accounts)
        preferred_currency = currency if in_currency else user.base_currency
        candidates = [
            account
            for account in pool
            if not (kind is TransactionKind.INCOME and account.type is AccountType.CREDIT_CARD)
        ] or pool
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
                    and account.currency == preferred_currency
                ),
                candidates[0],
            )
        return candidates[0]

    def _today(self, user: User) -> date:
        return self._clock.now().astimezone(ZoneInfo(user.timezone)).date()


def _check_currency(tag: str | None, account: Account) -> None:
    """A currency written next to an amount must be the account's: it is never converted or
    reinterpreted silently."""
    if tag is not None and tag != account.currency:
        currency = _CURRENCY_NAMES.get(account.currency, account.currency)
        raise DomainValidationError(
            CURRENCY_MISMATCH_MESSAGE.format(account=account.name, currency=currency)
        )


def _amount_in(found: FoundAmount, account: Account, unreadable_message: str) -> Money:
    """``found`` as an amount of the account's currency."""
    _check_currency(found.currency, account)
    amount = parse_amount(found.text, get_currency(account.currency))
    if amount is None:
        raise DomainValidationError(unreadable_message)
    return amount


def _transaction_input(plan: QuickEntryPlan) -> TransactionInput:
    if plan.kind is TransactionKind.TRANSFER:
        assert plan.to_account is not None and plan.to_amount is not None
        # The ledger needs to_amount only when the currencies differ.
        cross_currency = plan.to_amount.currency != plan.amount.currency
        return TransactionInput(
            kind=plan.kind,
            amount=plan.amount.to_decimal_string(),
            description=plan.description,
            occurred_on=plan.occurred_on,
            from_account_id=plan.account.id,
            to_account_id=plan.to_account.id,
            to_amount=plan.to_amount.to_decimal_string() if cross_currency else None,
        )
    assert plan.category is not None
    return TransactionInput(
        kind=plan.kind,
        amount=plan.amount.to_decimal_string(),
        description=plan.description,
        occurred_on=plan.occurred_on,
        account_id=plan.account.id,
        category_id=plan.category.id,
        payee=plan.payee,
    )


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
