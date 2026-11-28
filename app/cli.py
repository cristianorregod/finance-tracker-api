"""Administration commands.

Usage::

    python -m app.cli create-user --email E --name N [--role ADMIN|USER] [--timezone TZ]

The password is prompted (with confirmation) via getpass, or read from standard input with
``--password-stdin`` for non-interactive use.
"""

import argparse
import getpass
import sys
from collections.abc import Sequence

from sqlalchemy.exc import OperationalError

from app.core.clock import SystemClock
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_factory
from app.core.errors import DomainError
from app.identity.domain import Role
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.identity.service import UserService


class CommandError(Exception):
    """A user-facing failure: printed to stderr, exit code 1."""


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
    return parser


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Confirm password: ") != password:
        raise CommandError("Passwords do not match")
    return password


def _create_user(args: argparse.Namespace, settings: Settings) -> str:
    password = _read_password(args.password_stdin)
    engine = create_db_engine(settings)
    try:
        with create_session_factory(engine)() as session:
            service = UserService(
                users=SqlAlchemyUserRepository(session),
                clock=SystemClock(),
                default_timezone=settings.default_timezone,
            )
            user = service.create_user(
                email=args.email,
                name=args.name,
                password=password,
                role=Role(args.role),
                timezone=args.timezone,
            )
            session.commit()
    except OperationalError as exc:
        raise CommandError(
            "Database error. Is DATABASE_URL correct and is the schema migrated "
            "(`alembic upgrade head`)?"
        ) from exc
    finally:
        engine.dispose()
    return f"Created user {user.id} <{user.email}> with role {user.role.value}"


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "create-user":
            print(_create_user(args, settings or get_settings()))
    except (CommandError, DomainError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
