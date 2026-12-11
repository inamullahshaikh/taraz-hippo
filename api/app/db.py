from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .settings import S

pool = ConnectionPool(S.DATABASE_URL, kwargs={"row_factory": dict_row}, min_size=1, max_size=10, open=False)


@contextmanager
def tx():
    """One database step on the service's own login; what it changes is audited with source App."""
    if pool.closed:
        pool.open()
    with pool.connection() as conn, conn.transaction():
        # people are in hippo (file 6); no agent name is carried over from an earlier call's session (file 7)
        conn.execute("SELECT set_config('search_path', 'bomtree, hippo, public', true), set_config('hippo.agent', '', true), "
                     "set_config('bomtree.source', 'App', true)")
        yield conn
