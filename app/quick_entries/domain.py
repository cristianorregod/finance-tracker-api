"""Quick-entry domain model: the interpreted entry, its Siri reply and the ports it uses."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from app.accounts.domain import Account
from app.categories.domain import Category
from app.currencies.domain import Money
from app.quick_entries.parser import AccountMatch, CategoryMatch
from app.transactions.domain import TransactionKind


@dataclass(frozen=True, slots=True)
class QuickEntryRequest:
    """Either ``text`` ("45k almuerzo visa") or the structured fields of an Apple Pay
    transaction (``amount`` with optional ``merchant`` and ``card``)."""

    text: str | None = None
    amount: str | None = None
    merchant: str | None = None
    card: str | None = None
    occurred_on: date | None = None


@dataclass(frozen=True, slots=True)
class QuickEntryPlan:
    """How a quick entry was understood, ready to be recorded as a transaction."""

    kind: TransactionKind
    # Positive, in the account currency (the source account of a transfer).
    amount: Money
    occurred_on: date
    description: str
    payee: str | None
    # The account of an income or expense; the source account of a transfer.
    account: Account
    account_match: AccountMatch
    # None for transfers.
    category: Category | None = None
    category_match: CategoryMatch | None = None
    # Transfers only: the destination account and what it receives (equal to ``amount`` when
    # both accounts use the same currency).
    to_account: Account | None = None
    to_amount: Money | None = None
    # Transfers between currencies: the amount sent or the amount received was estimated
    # with the day's exchange rate (only one of them, the one the text did not say).
    amount_estimated: bool = False
    to_amount_estimated: bool = False

    @property
    def low_confidence(self) -> bool:
        return (
            self.account_match is AccountMatch.DEFAULT
            or self.category_match is CategoryMatch.FALLBACK
            or self.amount_estimated
            or self.to_amount_estimated
        )

    def confirmation(self) -> str:
        """Short Spanish sentence for Siri, e.g. "Listo: 45.000 pesos en Restaurantes con
        Tarjeta Visa." It says so when the account, the category or a transfer amount was a
        guess."""
        if self.kind is TransactionKind.TRANSFER:
            return self._transfer_confirmation()
        assert self.category is not None
        amount = spoken_amount(self.amount)
        if self.kind is TransactionKind.INCOME:
            sentence = f"Listo: ingreso de {amount} en {self.category.name} a {self.account.name}."
        else:
            sentence = f"Listo: {amount} en {self.category.name} con {self.account.name}."
        unsure_category = self.category_match is CategoryMatch.FALLBACK
        unsure_account = self.account_match is AccountMatch.DEFAULT
        if unsure_category and unsure_account:
            sentence += " No estoy seguro de la categoría ni de la cuenta; revísalas en la app."
        elif unsure_category:
            sentence += " No estoy seguro de la categoría; revísala en la app."
        elif unsure_account:
            sentence += " No estoy seguro de la cuenta; revísala en la app."
        return sentence

    def _transfer_confirmation(self) -> str:
        """ "Listo: transferencia de 20.000 pesos de Banco A a Ahorros." plus what the
        destination receives when the currencies differ."""
        assert self.to_account is not None and self.to_amount is not None
        sentence = (
            f"Listo: transferencia de {spoken_amount(self.amount)} de {self.account.name} "
            f"a {self.to_account.name}"
        )
        if self.to_amount.currency != self.amount.currency:
            sentence += f"; recibes {spoken_amount(self.to_amount)}"
        sentence += "."
        if self.amount_estimated or self.to_amount_estimated:
            sentence += " Es un estimado con la TRM del día; ajústalo en la app."
        return sentence


def _group_thousands(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def spoken_amount(money: Money) -> str:
    """ "45.000 pesos" (whole pesos) or "12,99 dólares": the currency as a word, because
    Siri's Spanish voice reads "$" as dollars."""
    unit = 10**money.currency.exponent
    if money.currency.code == "COP":
        pesos = (abs(money.amount) + unit // 2) // unit
        return f"{_group_thousands(pesos)} {'peso' if pesos == 1 else 'pesos'}"
    cents = abs(money.amount) * 100 // unit
    number = f"{_group_thousands(cents // 100)},{cents % 100:02d}"
    if money.currency.code == "USD":
        return f"{number} {'dólar' if cents == 100 else 'dólares'}"
    return f"{number} {money.currency.code}"


@dataclass(frozen=True, slots=True)
class PastEntry:
    description: str
    payee: str | None
    category_id: int


class QuickEntryHistory(Protocol):
    def recent_categorized(self, user_id: int, *, limit: int) -> list[PastEntry]:
        """The user's latest movements that have a category, newest first."""
        ...

    def recent_account_ids(self, user_id: int, kind: TransactionKind, *, limit: int) -> list[int]:
        """Accounts of the user's latest movements of ``kind``, newest first."""
        ...


@dataclass(frozen=True, slots=True)
class StoredResponse:
    id: int
    request_hash: str
    status_code: int
    # The JSON body exactly as first sent.
    body: str
    expires_at: datetime


class IdempotencyStore(Protocol):
    def get(self, user_id: int, scope: str, key: str) -> StoredResponse | None: ...

    def add(
        self,
        *,
        user_id: int,
        scope: str,
        key: str,
        request_hash: str,
        status_code: int,
        body: str,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        """Store a response. Raises ConflictError if the key is already stored."""
        ...

    def delete_expired(self, now: datetime) -> None: ...
