"""Database helpers. The agent writes ONLY to simulation tables, always inside a transaction."""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

def connect(path: str, check_same_thread: bool = True) -> sqlite3.Connection:
    """check_same_thread=False is used by the API, which serialises every request with a lock."""
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=check_same_thread)   # we control transactions
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con

def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

def business_ts(on=None) -> str:
    """Timestamp for a BUSINESS event (sent, received, quote date). on = 'YYYY-MM-DD' (the simulation clock)
    or a full timestamp; None = now. Audit columns always use now_utc()."""
    if on is None:
        return now_utc()
    s = str(on)
    return s + "T12:00:00Z" if len(s) == 10 else s

@contextmanager
def tx(con):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
