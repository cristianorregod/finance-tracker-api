"""Liveness/readiness probe."""

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.db import SessionDep
from app.core.errors import error_body

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health", response_model=None)
def health(session: SessionDep) -> dict[str, str] | JSONResponse:
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.exception("Health check failed: database is unreachable")
        session.rollback()
        return JSONResponse(
            status_code=503,
            content=error_body("service_unavailable", "Database is unavailable"),
        )
    return {"status": "ok"}
