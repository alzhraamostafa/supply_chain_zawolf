import sqlite3

import pytest


@pytest.fixture(autouse=True)
def close_sqlite_connections(monkeypatch):
    """Close every SQLite connection a test opened, so none is left to the garbage collector."""
    opened = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    yield
    for connection in opened:
        try:
            connection.close()
        except sqlite3.Error:
            pass