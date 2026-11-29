"""Application factory and the ASGI entry point (``uvicorn app.main:app``)."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.accounts.api import router as accounts_router
from app.budgets.api import router as budgets_router
from app.categories.api import router as categories_router
from app.core.clock import Clock, SystemClock
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_factory
from app.core.errors import register_exception_handlers
from app.core.rate_limit import SlidingWindowRateLimiter
from app.currencies.api import router as currencies_router
from app.funds.api import router as funds_router
from app.goals.api import router as goals_router
from app.health import router as health_router
from app.identity.api import router as identity_router
from app.loans.api import router as loans_router
from app.quick_entries.api import router as quick_entries_router
from app.recurrences.api import router as recurrences_router
from app.recurrences.api import upcoming_router
from app.reports.api import router as reports_router
from app.transactions.api import router as transactions_router

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    logging.basicConfig(level=level, format=LOG_FORMAT)
    logging.getLogger().setLevel(level)


def create_app(settings: Settings | None = None, *, clock: Clock | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()

    app = FastAPI(title="Finance Tracker API", version="2.0.0-dev", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.clock = clock or SystemClock()
    app.state.api_key_rate_limiter = SlidingWindowRateLimiter(
        limit=settings.api_key_rate_limit_per_minute,
        window=timedelta(minutes=1),
        clock=app.state.clock,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins or [],
        allow_credentials=False,  # Auth uses Bearer headers, never cookies.
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_exception_handlers(app)

    app.include_router(health_router)
    app.include_router(identity_router)
    app.include_router(currencies_router)
    app.include_router(accounts_router)
    app.include_router(categories_router)
    app.include_router(transactions_router)
    app.include_router(reports_router)
    app.include_router(quick_entries_router)
    app.include_router(budgets_router)
    app.include_router(funds_router)
    app.include_router(goals_router)
    app.include_router(loans_router)
    app.include_router(recurrences_router)
    app.include_router(upcoming_router)
    return app


def __getattr__(name: str) -> FastAPI:
    # `app` is created on first access (e.g. by `uvicorn app.main:app`) instead of at import
    # time, so importing this module (tests, tooling) never requires environment settings.
    if name == "app":
        application = create_app()
        globals()["app"] = application
        return application
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
