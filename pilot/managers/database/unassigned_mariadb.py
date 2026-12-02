from __future__ import annotations

from io import BufferedIOBase
from typing import NoReturn

from pilot.exceptions import DatabaseError
from pilot.managers.database.mariadb import MariaDBManager

NO_DATABASE_SERVER = (
    "This host has no database server yet. "
    'Attach one with "pilot setup remote-database <address of the database VM>".'
)
NOT_ATTACHED = "No database server is attached to this host yet."


class UnassignedMariaDBManager(MariaDBManager):
    """A host without a MariaDB server, waiting for one on a database VM.

    Every call that needs the server raises `NO_DATABASE_SERVER`. Health checks read as not reachable.
    """

    def missing_server(self) -> NoReturn:
        """Raise the error for an operation that needs the server."""
        raise DatabaseError(NO_DATABASE_SERVER)

    def is_running(self) -> bool:
        """No server runs for this host."""
        return False

    def is_reachable(self) -> bool:
        """No server answers for this host."""
        return False

    def is_healthy(self) -> bool:
        """No server answers for this host."""
        return False

    def has_valid_credentials(self, password: str | None = None) -> bool:
        """No server accepts a login for this host."""
        return False

    def provision(self) -> None:
        """Refuse: `pilot setup remote-database` attaches the server."""
        self.missing_server()

    def connect(self, password: str | None = None, cursorclass=None):
        """Refuse: there is no server to connect to."""
        self.missing_server()

    def run_admin_sql(self, sql: str) -> str:
        """Refuse: there is no server to run SQL on."""
        self.missing_server()

    def import_sql(self, db_name: str, dump: BufferedIOBase) -> None:
        """Refuse: there is no server to import into."""
        self.missing_server()

    def _run_sql_as_superuser(self, sql: str) -> None:
        """Refuse: there is no server to run SQL on."""
        self.missing_server()

    def _control(self, action: str) -> None:
        """Refuse: there is no server to start, stop or restart."""
        self.missing_server()

    def _require_managed_server(self) -> None:
        """Refuse every change to the server's configuration."""
        self.missing_server()
