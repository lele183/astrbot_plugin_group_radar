"""Short, independent SQLite transactions for per-group durable work."""

import sqlite3
from contextlib import closing, contextmanager


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        with db:
            yield db
