"""Database access for the gateway and the separate location catalog."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from fastapi import Request

from domain.persistence.uow import SQLAlchemyUnitOfWork


def unit_of_work(request: Request, *, write: bool = False) -> SQLAlchemyUnitOfWork:
    return SQLAlchemyUnitOfWork(request.app.state.session_factory, write=write)


class LocationStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def transaction(self, *, write: bool = False):
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.row_factory = sqlite3.Row
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()
