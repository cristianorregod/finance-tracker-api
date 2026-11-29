"""Administration commands.

Usage::

    python -m app.cli create-user --email E --name N [--role ADMIN|USER] [--timezone TZ]
    python -m app.cli fx sync-trm --from YYYY-MM-DD --to YYYY-MM-DD
    python -m app.cli fx recalculate-base --currency USD --from YYYY-MM-DD [--to YYYY-MM-DD]
    python -m app.cli categories seed-defaults

The password is prompted (with confirmation) via getpass, or read from standard input with
``--password-stdin`` for non-interactive use.
"""

import argparse
import getpass
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.categories.service import DefaultCategoriesProvisioner, create_default_tree
from app.core.clock import SystemClock
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_factory
from app.core.errors import DomainError
from app.currencies.domain import ExchangeRateSourceError, TrmSource
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import TRM_CURRENCY, ExchangeRateService, TrmSyncService
from app.currencies.trm import DatosGovTrmSource
from app.identity.domain import Role
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.identity.service import UserService
from app.transactions.api import build_transaction_service


class CommandError(Exception):
    """A user-facing failure: printed to stderr, exit code 1."""


def _iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a YYYY-MM-DD date, got {value!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="Finance Tracker administration commands."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create_user = commands.add_parser("create-user", help="Create a user account.")
    create_user.add_argument("--email", required=True)
    create_user.add_argument("--name", required=True)
    create_user.add_argument(
        "--role", type=str.upper, choices=[role.value for role in Role], default=Role.USER.value
    )
    create_user.add_argument("--timezone", default=None, help="Defaults to DEFAULT_TIMEZONE.")
    create_user.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from the first line of standard input instead of prompting.",
    )

    fx = commands.add_parser("fx", help="Exchange rate commands.")
    fx_commands = fx.add_subparsers(dest="fx_command", required=True)
    sync_trm = fx_commands.add_parser(
        "sync-trm",
        help="Import the official COP/USD TRM from datos.gov.co. Manual rates are kept.",
    )
    sync_trm.add_argument("--from", dest="start", type=_iso_date, required=True)
    sync_trm.add_argument("--to", dest="end", type=_iso_date, required=True)
    recalculate = fx_commands.add_parser(
        "recalculate-base",
        help="Recompute the base-currency amounts of movements in a currency (e.g. after "
        "correcting a past rate).",
    )
    recalculate.add_argument("--currency", required=True)
    recalculate.add_argument("--from", dest="start", type=_iso_date, required=True)
    recalculate.add_argument("--to", dest="end", type=_iso_date, default=None)

    categories = commands.add_parser("categories", help="Category commands.")
    category_commands = categories.add_subparsers(dest="categories_command", required=True)
    category_commands.add_parser(
        "seed-defaults",
        help="Create the default category tree for every user that has no categories yet.",
    )
    return parser


@contextmanager
def _session(settings: Settings) -> Iterator[Session]:
    """A session committed on success, with database errors turned into a CommandError."""
    engine = create_db_engine(settings)
    try:
        with create_session_factory(engine)() as session:
            yield session
            session.commit()
    except OperationalError as exc:
        raise CommandError(
            "Database error. Is DATABASE_URL correct and is the schema migrated "
            "(`alembic upgrade head`)?"
        ) from exc
    finally:
        engine.dispose()


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Confirm password: ") != password:
        raise CommandError("Passwords do not match")
    return password


def _create_user(args: argparse.Namespace, settings: Settings) -> str:
    password = _read_password(args.password_stdin)
    with _session(settings) as session:
        clock = SystemClock()
        service = UserService(
            users=SqlAlchemyUserRepository(session),
            clock=clock,
            default_timezone=settings.default_timezone,
            provisioner=DefaultCategoriesProvisioner(
                categories=SqlAlchemyCategoryRepository(session), clock=clock
            ),
        )
        user = service.create_user(
            email=args.email,
            name=args.name,
            password=password,
            role=Role(args.role),
            timezone=args.timezone,
        )
    return f"Created user {user.id} <{user.email}> with role {user.role.value}"


def _sync_trm(args: argparse.Namespace, settings: Settings, source: TrmSource) -> str:
    clock = SystemClock()
    with _session(settings) as session:
        rates = SqlAlchemyExchangeRateRepository(session)
        service = TrmSyncService(rates=rates, source=source, clock=clock)
        try:
            result = service.sync(args.start, args.end)
        except ExchangeRateSourceError as exc:
            raise CommandError(f"Could not fetch the TRM: {exc}") from exc
        recalculated = 0
        if result.inserted or result.updated:
            # New or corrected rates change the valuation of movements dated in the range.
            last_day = ExchangeRateService(rates=rates, clock=clock).last_day_applied(
                TRM_CURRENCY.code, args.end
            )
            recalculated = build_transaction_service(session, clock).recalculate_base_amounts(
                TRM_CURRENCY.code, args.start, last_day
            )
    return (
        f"TRM {args.start.isoformat()}..{args.end.isoformat()}: {result.inserted} inserted, "
        f"{result.updated} updated, {result.unchanged} unchanged, "
        f"{result.kept_manual} manual rates kept; {recalculated} movements revalued"
    )


def _recalculate_base(args: argparse.Namespace, settings: Settings) -> str:
    if args.end is not None and args.start > args.end:
        raise CommandError("--from must be on or before --to")
    with _session(settings) as session:
        currency = args.currency.strip().upper()
        changed = build_transaction_service(session, SystemClock()).recalculate_base_amounts(
            currency, args.start, args.end
        )
    return f"Recalculated the base amounts of {changed} {currency} movements"


def _seed_default_categories(settings: Settings) -> str:
    with _session(settings) as session:
        categories = SqlAlchemyCategoryRepository(session)
        now = SystemClock().now()
        user_ids = SqlAlchemyUserRepository(session).list_ids()
        seeded = sum(1 for user_id in user_ids if create_default_tree(categories, user_id, now))
    return f"Created the default categories for {seeded} of {len(user_ids)} users"


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    trm_source: TrmSource | None = None,
) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "create-user":
            print(_create_user(args, settings or get_settings()))
        elif args.command == "fx" and args.fx_command == "sync-trm":
            print(_sync_trm(args, settings or get_settings(), trm_source or DatosGovTrmSource()))
        elif args.command == "fx" and args.fx_command == "recalculate-base":
            print(_recalculate_base(args, settings or get_settings()))
        elif args.command == "categories" and args.categories_command == "seed-defaults":
            print(_seed_default_categories(settings or get_settings()))
    except (CommandError, DomainError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
