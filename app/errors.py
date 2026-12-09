"""Turn database errors into HTTP responses.

The mapping goes by SQLSTATE (the error's code), never by message text. The
codes come from db/004_error_codes.sql.
"""

import logging

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg import errors as pg
from psycopg_pool import PoolTimeout

log = logging.getLogger("misa.api")

# Order matters only for readability: each class is a distinct SQLSTATE.
STATUS_BY_ERROR: dict[type[psycopg.Error], int] = {
    pg.InsufficientPrivilege: 403,         # 42501 not ADMIN / MERCH_OFFICER
    pg.NoDataFound: 404,                   # P0002 order doesn't exist
    pg.ObjectNotInPrerequisiteState: 409,  # 55000 invalid transition, out of stock
    pg.CheckViolation: 409,                # 23514 a table constraint caught it (last line of defence)
    pg.InvalidParameterValue: 400,         # 22023 empty cart, missing reason, bad quantity
    pg.InvalidTextRepresentation: 400,     # 22P02 malformed value, e.g. a bad uuid in the cart
}


# Postgres rolled the whole transaction back because it collided with another
# one: 40P01 deadlock, 40001 serialization failure. Nothing was changed, so
# the same request can simply be sent again. In psycopg these are subclasses
# of OperationalError, so they must be caught before the "database
# unavailable" branch below, or a deadlock gets logged as an outage.
RETRYABLE_ERRORS = (pg.DeadlockDetected, pg.SerializationFailure)


def _status_for(exc: psycopg.Error) -> int | None:
    for cls, status in STATUS_BY_ERROR.items():
        if isinstance(exc, cls):
            return status
    return None


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(psycopg.Error)
    async def database_error(request: Request, exc: psycopg.Error) -> JSONResponse:
        status = _status_for(exc)
        if status is not None:
            # An expected rule violation. The message was written for humans
            # in 002/004 and holds no secrets, so it's safe to return.
            return JSONResponse(
                status_code=status,
                content={"detail": exc.diag.message_primary, "sqlstate": exc.sqlstate},
            )

        if isinstance(exc, RETRYABLE_ERRORS):
            # The database is fine; two transactions got in each other's way.
            # Since db/005_lock_order.sql this shouldn't happen, so a warning
            # here points at a lock-order bug, not at the server.
            log.warning("transaction rolled back by Postgres (sqlstate %s): %s",
                        exc.sqlstate, exc.diag.message_primary)
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": "1"},
                content={"detail": "Conflicting update, please retry", "sqlstate": exc.sqlstate},
            )

        if isinstance(exc, psycopg.OperationalError):
            # Can't reach the database: server stopped, firewall, wrong password.
            log.error("database unavailable: %s", exc)
            return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

        # Anything else is a bug. Log everything, tell the client nothing.
        log.exception("unexpected database error (sqlstate %s)", exc.sqlstate)
        return JSONResponse(status_code=500, content={"detail": "Internal error"})

    @app.exception_handler(PoolTimeout)
    async def pool_timeout(request: Request, exc: PoolTimeout) -> JSONResponse:
        # No connection became free within the pool timeout. Either every
        # connection is busy or the database can't be reached at all.
        log.error("no database connection available: %s", exc)
        return JSONResponse(status_code=503, content={"detail": "Database unavailable"})
