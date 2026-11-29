"""SQLAlchemy adapters and wiring for the migration."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.accounts.service import AccountService
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.categories.service import DefaultCategoriesProvisioner
from app.core.clock import Clock
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.migration.service import MigrationService, RateSync
from app.reports.api import build_report_service
from app.transactions.api import build_transaction_service
from app.transactions.domain import TransactionSource
from app.transactions.infrastructure import SqlAlchemyAccountUsage, TransactionModel


class SqlAlchemyMigrationLedger:
    """The migration's view of what it already wrote."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def source_refs(self, user_id: int) -> set[str]:
        query = select(TransactionModel.source_ref).where(
            TransactionModel.user_id == user_id,
            TransactionModel.source == TransactionSource.MIGRATION.value,
            TransactionModel.source_ref.is_not(None),
        )
        return {ref for ref in self._session.scalars(query) if ref is not None}

    def find_id(self, user_id: int, source_ref: str) -> int | None:
        query = select(TransactionModel.id).where(
            TransactionModel.user_id == user_id,
            TransactionModel.source == TransactionSource.MIGRATION.value,
            TransactionModel.source_ref == source_ref,
        )
        return self._session.scalar(query.limit(1))


def build_migration_service(
    session: Session, clock: Clock, *, default_timezone: str, sync_rates: RateSync
) -> MigrationService:
    categories = SqlAlchemyCategoryRepository(session)
    transactions = build_transaction_service(session, clock)
    return MigrationService(
        users=SqlAlchemyUserRepository(session),
        provisioner=DefaultCategoriesProvisioner(categories=categories, clock=clock),
        categories=categories,
        accounts=AccountService(
            accounts=SqlAlchemyAccountRepository(session),
            usage=SqlAlchemyAccountUsage(session),
            opening_balances=transactions,
            clock=clock,
        ),
        transactions=transactions,
        reports=build_report_service(session, clock),
        rates=ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock),
        ledger=SqlAlchemyMigrationLedger(session),
        sync_rates=sync_rates,
        clock=clock,
        default_timezone=default_timezone,
    )
