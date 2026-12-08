"""Database access: one connection pool, one transaction per request.

The API connects as misa_app, so RLS and the function grants from
db/003_rls.sql apply to everything it does.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from psycopg import Connection
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import Settings


def create_pool(settings: Settings) -> ConnectionPool:
    """Build the pool. It is opened when the app starts (see main.lifespan).

    Why a pool: opening a Postgres connection costs a TLS handshake and a
    server process, and B1ms only has about 50 connection slots. The Phase 2
    race test ran out of them. A pool keeps a few connections open and lends
    them to requests one at a time, so the database never sees more than
    pool_max_size connections from this app.
    """
    conninfo = make_conninfo(
        host=settings.db_host,
        port=settings.db_port,
        dbname=settings.db_name,
        user=settings.db_user,
        password=settings.db_password.get_secret_value(),
        sslmode=settings.db_sslmode,
        connect_timeout=10,
        application_name="misa-api",
    )
    return ConnectionPool(
        conninfo,
        min_size=settings.pool_min_size,
        max_size=settings.pool_max_size,
        # How long a request waits for a free connection before giving up
        # (PoolTimeout, mapped to 503).
        timeout=10,
        # Test a connection before lending it out. Azure drops idle
        # connections, and a stopped server kills all of them.
        check=ConnectionPool.check_connection,
        kwargs={"row_factory": dict_row},
        open=False,
    )


@contextmanager
def transaction(pool: ConnectionPool, user_id: UUID | None) -> Iterator[Connection]:
    """Borrow a connection, start a transaction and say who is calling.

    Commits if the block finishes, rolls back if it raises, and always gives
    the connection back to the pool.

    Identity uses set_config(..., true) rather than SET LOCAL: SET can't take
    a query parameter, and pasting the id into the SQL string would invite
    injection. The third argument, true, means "local to this transaction",
    exactly like SET LOCAL. When the transaction ends the setting is gone, so
    the next request that borrows this connection can't inherit the identity.
    An empty string means "nobody": current_app_user_id() turns it into null.
    """
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "select set_config('app.user_id', %s, true)",
                [str(user_id) if user_id else ""],
            )
            yield conn
