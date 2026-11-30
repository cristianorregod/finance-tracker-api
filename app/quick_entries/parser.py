"""Deterministic quick-entry parsing: amounts, accounts and categories. No I/O.

The amount formats and the keyword tables mirror the app's quick-text parser
(finance-tracker-app, ``src/features/quick-entry/model/quick-text.ts`` and ``parseAmount`` in
``src/shared/lib/money.ts``). The server is the source of truth: change both together.
Transfer detection exists only here.
"""

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum, StrEnum

from app.accounts.domain import Account, AccountType
from app.categories.domain import Category, CategoryKind
from app.core.text import fold, words
from app.currencies.domain import Currency, Money

# --- Amounts -----------------------------------------------------------------------------

# Digits a person types for each currency: whole pesos, cents for dollars.
_INPUT_DECIMALS = {"COP": 0, "USD": 2}
_MAX_DIGITS = 18
_THOUSANDS = re.compile(r"^\d{1,3}(\.\d{3})+(,\d+)?$")
# "45,000.00", as an iPhone set to English formats a Wallet amount.
_COMMA_THOUSANDS = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$")
_PLAIN_NUMBER = re.compile(r"^(\d*)(?:\.(\d*))?$")
_THOUSAND_SUFFIX = re.compile(r"(k|mil)$")
_MILLION_SUFFIX = re.compile(r"(m|millon|millones)$")

# The first number in a text, with an optional multiplier word ("45k", "12 mil").
_AMOUNT_IN_TEXT = re.compile(r"(\d[\d.,]*)\s*(k|mil|millones|millon|m)?(?![a-z])")
# A word that is (part of) the amount.
_AMOUNT_WORD = re.compile(r"^(us)?\$?\d[\d.,]*(k|mil|m|millon|millones)?$")
_SUFFIX_WORDS = frozenset({"k", "mil", "m", "millon", "millones"})
_SUFFIX_ALIASES = {"mil": "k", "millon": "m", "millones": "m"}
_TRAILING_PUNCTUATION = ".,;:!?¡¿"
# "dólar(es)", "usd" or "us$" written in a text (matched on the folded text).
_DOLLAR_WORDS = re.compile(r"(?<![a-z])(dolar|dolares|usd)(?![a-z])|(?<![a-z])us\$")
# A currency written right before an amount ("US$ 12", "USD 12", "COP 45.000") or right after
# it ("12 dólares", "45 mil pesos", "2 millones de pesos"). A bare "$" says nothing.
_CURRENCY_BEFORE = re.compile(r"(?<![a-z])(us\$|usd|cop)\s*$")
_CURRENCY_AFTER = re.compile(r"\s*(?:de\s+)?(dolares|dolar|usd|pesos|peso|cop)(?![a-z])")
_TAG_CURRENCIES = {
    "us$": "USD",
    "usd": "USD",
    "dolar": "USD",
    "dolares": "USD",
    "cop": "COP",
    "peso": "COP",
    "pesos": "COP",
}


def parse_amount(
    text: str, currency: Currency, *, allow_comma_grouping: bool = False
) -> Money | None:
    """What a person typed or dictated as an amount: "45k", "1.250.000", "12,99",
    "2,5 millones", "$ 80.000", "US$ 12,99". None when it is not a positive number.

    - ``k``/``mil`` multiply by a thousand, ``m``/``millon(es)`` by a million.
    - Dots grouped in threes are thousands separators; otherwise a comma or dot is the
      decimal mark. ``allow_comma_grouping`` also reads "45,000.00" as forty-five thousand.
    - COP rounds to whole pesos and USD to cents (half up).
    """
    value = re.sub(r"cop|usd|us|\$|\s", "", fold(text))
    value = value.rstrip(_TRAILING_PUNCTUATION)
    if not value:
        return None

    multiplier = 0
    if suffix := _THOUSAND_SUFFIX.search(value):
        multiplier = 3
        value = value[: suffix.start()]
    elif suffix := _MILLION_SUFFIX.search(value):
        multiplier = 6
        value = value[: suffix.start()]

    if allow_comma_grouping and _COMMA_THOUSANDS.match(value):
        value = value.replace(",", "")
    elif _THOUSANDS.match(value):
        value = value.replace(".", "").replace(",", ".", 1)
    else:
        value = value.replace(",", ".", 1)

    match = _PLAIN_NUMBER.match(value)
    if not match:
        return None
    whole, fraction = match.group(1), match.group(2) or ""
    digits = whole + fraction
    if not digits or len(digits) > _MAX_DIGITS:
        return None

    decimals = _INPUT_DECIMALS.get(currency.code, 2)
    scaled = int(digits) * 10 ** (multiplier + decimals)
    divisor = 10 ** len(fraction)
    rounded = (scaled + divisor // 2) // divisor
    minor_units = rounded * 10 ** (currency.exponent - decimals)
    return Money(minor_units, currency) if minor_units > 0 else None


def round_to_input(value: Decimal, currency: Currency) -> Money:
    """A positive amount in major units, rounded half up the way a person writes it: whole
    pesos, cents for dollars."""
    decimals = _INPUT_DECIMALS.get(currency.code, 2)
    whole = int(value.scaleb(decimals).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return Money(whole * 10 ** (currency.exponent - decimals), currency)


@dataclass(frozen=True, slots=True)
class FoundAmount:
    # Normalized for parse_amount ("45 mil" → "45k").
    text: str
    # The currency code written next to the amount ("100 dólares" → "USD"), if any.
    currency: str | None


def find_amounts(text: str) -> list[FoundAmount]:
    """Every amount written in ``text``, in order, with the currency it is tagged with."""
    folded = fold(text)
    found = []
    for match in _AMOUNT_IN_TEXT.finditer(folded):
        suffix = match.group(2) or ""
        tag = _CURRENCY_BEFORE.search(folded, 0, match.start()) or _CURRENCY_AFTER.match(
            folded, match.end()
        )
        found.append(
            FoundAmount(
                text=match.group(1).rstrip(".,") + _SUFFIX_ALIASES.get(suffix, suffix),
                currency=_TAG_CURRENCIES[tag.group(1)] if tag else None,
            )
        )
    return found


def find_amount_text(text: str) -> str | None:
    """The first amount written in ``text``, normalized for parse_amount."""
    return next((found.text for found in find_amounts(text)), None)


def mentions_dollars(text: str) -> bool:
    """Whether the text says the amount is in dollars ("12 dólares", "12 usd", "US$ 12")."""
    return bool(_DOLLAR_WORDS.search(fold(text)))


def is_amount_word(token: str) -> bool:
    key = fold(token).rstrip(_TRAILING_PUNCTUATION)
    return bool(_AMOUNT_WORD.match(key)) or key in _SUFFIX_WORDS


# --- Accounts ----------------------------------------------------------------------------


class AccountMatch(StrEnum):
    # A user alias or one of the built-in aliases ("visa", "efectivo").
    ALIAS = "alias"
    NAME = "name"
    # Nothing in the text named an account: the most recently used one was taken.
    DEFAULT = "default"


AccountTest = Callable[[Account, str], bool]

# Built-in aliases (the app's AL table): how to recognize an account among the user's own.
BUILTIN_ACCOUNT_ALIASES: tuple[tuple[re.Pattern[str], AccountTest], ...] = (
    (re.compile(r"^visa$"), lambda _, name: "visa" in name),
    (re.compile(r"^(master|mastercard|mc)$"), lambda _, name: "master" in name),
    (
        re.compile(r"^(efectivo|cash)$"),
        lambda account, name: account.type is AccountType.CASH or "efectivo" in name,
    ),
    (re.compile(r"^nomina$"), lambda _, name: "nomina" in name),
    (
        re.compile(r"^ahorros?$"),
        lambda account, name: account.type is AccountType.SAVINGS or "ahorro" in name,
    ),
)

# Words too generic to identify an account by themselves.
GENERIC_WORDS = frozenset(
    {"cuenta", "tarjeta", "de", "del", "la", "el", "banco", "credito", "debito", "usd", "cop"}
)
_MIN_NAME_WORD_LENGTH = 3


@dataclass(frozen=True, slots=True)
class FoundAccount:
    account: Account
    match: AccountMatch
    # Indices of the tokens that named the account (left out of the description).
    tokens: frozenset[int]


def _token_key(token: str) -> str:
    return " ".join(words(token))


def _only(accounts: Iterable[Account], test: AccountTest) -> Account | None:
    found = [account for account in accounts if test(account, fold(account.name))]
    return found[0] if len(found) == 1 else None


def _find_phrase(haystack: Sequence[str], phrase: Sequence[str]) -> range | None:
    size = len(phrase)
    for start in range(len(haystack) - size + 1):
        if list(haystack[start : start + size]) == list(phrase):
            return range(start, start + size)
    return None


def _usable_name(account: Account) -> list[str]:
    name = words(account.name)
    if len(name) == 1 and (len(name[0]) < _MIN_NAME_WORD_LENGTH or name[0] in GENERIC_WORDS):
        return []
    return name


def _longest_phrase(
    tokens: Sequence[str],
    accounts: Sequence[Account],
    phrases: Callable[[Account], Iterable[Sequence[str]]],
    skip: frozenset[int],
    earliest: bool,
) -> tuple[Account, frozenset[int]] | None:
    """The account with the longest phrase found in the tokens, if exactly one has it (with
    ``earliest``, the first one mentioned when several have it in different places)."""
    # A skipped token becomes an empty word, which no phrase contains: phrases never span it.
    flat = [
        (word, index)
        for index, token in enumerate(tokens)
        for word in ([""] if index in skip else words(token))
    ]
    flat_words = [word for word, _ in flat]
    best: dict[int, tuple[int, range]] = {}
    for account in accounts:
        for phrase in phrases(account):
            span = _find_phrase(flat_words, phrase) if phrase else None
            if span is not None and len(span) > best.get(account.id, (0, range(0)))[0]:
                best[account.id] = (len(span), span)
    if not best:
        return None
    longest = max(length for length, _ in best.values())
    winners = [account_id for account_id, (length, _) in best.items() if length == longest]
    if len(winners) > 1 and earliest:
        starts = sorted((best[account_id][1].start, account_id) for account_id in winners)
        # Two accounts sharing the same words stay ambiguous.
        if starts[0][0] != starts[1][0]:
            winners = [starts[0][1]]
    if len(winners) != 1:
        return None
    account = next(account for account in accounts if account.id == winners[0])
    return account, frozenset(flat[position][1] for position in best[account.id][1])


def find_account(
    tokens: Sequence[str],
    accounts: Sequence[Account],
    *,
    skip: frozenset[int] = frozenset(),
    earliest: bool = False,
) -> FoundAccount | None:
    """The account the tokens name, in order of precedence: a user alias, the account name,
    a built-in alias, then one word of the account name. Ambiguous matches are ignored.

    Tokens in ``skip`` are left out. With ``earliest``, two accounts named in different
    places are not ambiguous: the first one mentioned wins (to find both ends of a transfer).
    """
    by_alias = _longest_phrase(
        tokens,
        accounts,
        lambda account: (alias.split() for alias in account.aliases),
        skip,
        earliest,
    )
    if by_alias is not None:
        return FoundAccount(by_alias[0], AccountMatch.ALIAS, by_alias[1])
    by_name = _longest_phrase(
        tokens, accounts, lambda account: [_usable_name(account)], skip, earliest
    )
    if by_name is not None:
        return FoundAccount(by_name[0], AccountMatch.NAME, by_name[1])

    keys = [_token_key(token) for token in tokens]
    for index, key in enumerate(keys):
        if index in skip:
            continue
        for pattern, test in BUILTIN_ACCOUNT_ALIASES:
            if pattern.search(key) and (account := _only(accounts, test)):
                return FoundAccount(account, AccountMatch.ALIAS, frozenset({index}))
    for index, key in enumerate(keys):
        if index in skip:
            continue
        if len(key) < _MIN_NAME_WORD_LENGTH or key in GENERIC_WORDS or " " in key:
            continue
        account = _only(accounts, lambda _, name, key=key: key in name.split())
        if account is not None:
            return FoundAccount(account, AccountMatch.NAME, frozenset({index}))
    return None


# --- Transfers ---------------------------------------------------------------------------


class TransferStrength(StrEnum):
    # "transferí", "traslado": always a transfer; the two accounts must be clear.
    STRONG = "strong"
    # "pasé", "moví", "envié": a transfer only when two accounts are named.
    WEAK = "weak"


# Matched against folded words: "transferí", "transferencia", "transfiero", "trasladé"…
_STRONG_TRANSFER_WORD = re.compile(r"^(transfer|transfiero$|traslad)")
_WEAK_TRANSFER_WORDS = frozenset({"pase", "movi", "envie"})
# "recibí 480 dólares": the word before the received amount, left out of the description.
_RECEIVED_WORD = re.compile(r"^recib")
_FROM_MARKERS = frozenset({"de", "desde", "del"})
_TO_MARKERS = frozenset({"a", "al", "hacia", "para"})
# Words between a marker and the account it introduces ("a mi cuenta de ahorros").
_MARKER_FILLER = frozenset({"el", "la", "los", "las", "mi", "mis", "cuenta", "tarjeta"})
_ACCOUNT_NOUNS = frozenset({"cuenta", "tarjeta"})


@dataclass(frozen=True, slots=True)
class TransferWords:
    strength: TransferStrength
    # Indices of the transfer words (left out of the description).
    tokens: frozenset[int]


@dataclass(frozen=True, slots=True)
class TransferAccounts:
    source: FoundAccount
    destination: FoundAccount
    # Indices of the "de"/"a" markers that introduce the accounts, with their filler words.
    markers: frozenset[int]


class _Direction(Enum):
    FROM = "from"
    TO = "to"


def find_transfer_words(tokens: Sequence[str]) -> TransferWords | None:
    """The words that make a text a transfer; any strong word makes it strong."""
    keys = [_token_key(token) for token in tokens]
    strong = frozenset(i for i, key in enumerate(keys) if _STRONG_TRANSFER_WORD.match(key))
    weak = frozenset(i for i, key in enumerate(keys) if key in _WEAK_TRANSFER_WORDS)
    if strong:
        return TransferWords(TransferStrength.STRONG, strong | weak)
    return TransferWords(TransferStrength.WEAK, weak) if weak else None


def is_received_word(token: str) -> bool:
    return bool(_RECEIVED_WORD.match(_token_key(token)))


def _marker_before(
    keys: Sequence[str], account_tokens: frozenset[int], taken: frozenset[int]
) -> tuple[_Direction | None, frozenset[int]]:
    """The "from"/"to" marker right before an account, past filler words, and the indices
    from the marker to the account."""
    index = min(account_tokens) - 1
    passed: list[int] = []
    while index >= 0 and index not in taken:
        key = keys[index]
        if key == "de" and index > 0 and keys[index - 1] in _ACCOUNT_NOUNS:
            # "cuenta de ahorros": part of how the account is called, not a marker.
            passed.append(index)
        elif key in _FROM_MARKERS:
            return _Direction.FROM, frozenset((*passed, index))
        elif key in _TO_MARKERS:
            return _Direction.TO, frozenset((*passed, index))
        elif key in _MARKER_FILLER:
            passed.append(index)
        else:
            break
        index -= 1
    return None, frozenset()


def find_transfer_accounts(
    tokens: Sequence[str], accounts: Sequence[Account], *, skip: frozenset[int] = frozenset()
) -> TransferAccounts | None:
    """Two different accounts named in the tokens, with the same matching as find_account.

    The account after "de"/"desde"/"del" is the source and the one after "a"/"al"/"hacia"/
    "para" the destination; without markers, the first one mentioned is the source.
    """
    first = find_account(tokens, accounts, skip=skip, earliest=True)
    if first is None:
        return None
    others = [account for account in accounts if account.id != first.account.id]
    second = find_account(tokens, others, skip=skip | first.tokens, earliest=True)
    if second is None:
        return None
    first, second = sorted((first, second), key=lambda found: min(found.tokens))
    keys = [_token_key(token) for token in tokens]
    taken = first.tokens | second.tokens
    first_direction, first_markers = _marker_before(keys, first.tokens, taken)
    second_direction, second_markers = _marker_before(keys, second.tokens, taken)
    swap = (first_direction is _Direction.TO and second_direction is not _Direction.TO) or (
        second_direction is _Direction.FROM and first_direction is not _Direction.FROM
    )
    source, destination = (second, first) if swap else (first, second)
    return TransferAccounts(source, destination, first_markers | second_markers)


# --- Categories --------------------------------------------------------------------------


class CategoryMatch(StrEnum):
    KEYWORD = "keyword"
    # A category name written in the text ("30k vehículo").
    NAME = "name"
    # The category used most often with the same description or merchant.
    HISTORY = "history"
    # Nothing matched: "Otros gastos".
    FALLBACK = "fallback"


# Keywords → default category name (the app's KW table). Matched against the folded text;
# the first hit wins. Income keywords make the entry an income.
CATEGORY_KEYWORDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"almuerzo|cena|restaurante|cafe|brunch"), "Restaurantes"),
    (re.compile(r"mercado|super|fruver"), "Mercado"),
    (re.compile(r"domicilio|rappi"), "Domicilios"),
    (re.compile(r"gasolina|tanqueo|combustible"), "Combustible"),
    (re.compile(r"taxi|uber|bus\b|metro"), "Taxi y transporte público"),
    (re.compile(r"parqueadero|peaje"), "Parqueaderos y peajes"),
    (re.compile(r"gym|gimnasio"), "Gimnasio"),
    (re.compile(r"streaming|suscripcion|netflix|spotify"), "Suscripciones"),
    (re.compile(r"regalo"), "Regalos y donaciones"),
    (re.compile(r"drogueria|medicamento|farmacia"), "Medicamentos"),
    (re.compile(r"cine|concierto|salida"), "Salidas"),
    (re.compile(r"ropa|zapato|camisa"), "Ropa"),
    (re.compile(r"salario|sueldo|nomina"), "Salario"),
)

FALLBACK_CATEGORY_NAME = "Otros gastos"


def selectable_categories(
    categories: Sequence[Category], kinds: Sequence[CategoryKind]
) -> list[Category]:
    """Categories a movement can use, kind by kind: every active category, plus active groups
    without categories (such as "Impuestos"), used directly. Same rule as the app."""
    children: dict[int, list[Category]] = {}
    for category in categories:
        if category.parent_id is not None:
            children.setdefault(category.parent_id, []).append(category)
    options: list[Category] = []
    for kind in kinds:
        for group in categories:
            if group.parent_id is not None or group.kind is not kind or group.is_archived:
                continue
            members = children.get(group.id)
            options.extend(
                [child for child in members if not child.is_archived] if members else [group]
            )
    return options


def find_category_by_name(options: Sequence[Category], name: str) -> Category | None:
    target = fold(name)
    return next((option for option in options if fold(option.name) == target), None)


def category_for_text(
    text: str, options: Sequence[Category]
) -> tuple[Category, CategoryMatch] | None:
    """By keyword, else by a category name written in the text (longest name first)."""
    folded = fold(text)
    for pattern, name in CATEGORY_KEYWORDS:
        if pattern.search(folded) and (category := find_category_by_name(options, name)):
            return category, CategoryMatch.KEYWORD
    text_words = words(text)
    for option in sorted(options, key=lambda option: len(option.name), reverse=True):
        if _find_phrase(text_words, words(option.name)):
            return option, CategoryMatch.NAME
    return None


# --- Description -------------------------------------------------------------------------

# Connectors and filler words dropped at the edges of a dictated description, so
# "almuerzo con la tarjeta" becomes "Almuerzo".
_EDGE_WORDS = frozenset(
    {
        "a",
        "al",
        "con",
        "de",
        "del",
        "el",
        "en",
        "la",
        "las",
        "lo",
        "los",
        "mi",
        "para",
        "por",
        "y",
        "peso",
        "pesos",
        "dolar",
        "dolares",
        "usd",
        "cop",
        "tarjeta",
        "cuenta",
    }
)


def description_from(tokens: Sequence[str]) -> str:
    """The remaining words, without filler words at the edges, capitalized."""
    kept = [token for token in tokens if words(token)]
    while kept and _token_key(kept[0]) in _EDGE_WORDS:
        kept.pop(0)
    while kept and _token_key(kept[-1]) in _EDGE_WORDS:
        kept.pop()
    text = " ".join(kept).strip(_TRAILING_PUNCTUATION + " ")
    return text[:1].upper() + text[1:]
