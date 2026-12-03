from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.server.ssh_keys import (
    AuthorizedKeysStore,
    InvalidSSHKeyError,
    LastSSHKeyError,
    SSHKey,
    SSHKeyAlreadyExistsError,
    SSHKeyNotFoundError,
)

if TYPE_CHECKING:
    from pilot.core.agent.client import AgentClient
    from pilot.core.bench import Bench
    from pilot.core.bench.directory import BenchDirectory
    from pilot.core.server.auto_update import AutoUpdate


class Server:
    """The host Pilot runs on: its installation folder, benches and SSH keys."""

    @property
    def root(self) -> Path:
        """The folder Pilot is installed in, which holds the pilot package and benches/."""
        import pilot as package

        return Path(package.__file__).parent.parent

    @property
    def benches_dir(self) -> Path:
        """The folder that holds every bench on this host."""
        return self.root / "benches"

    @property
    def benches(self) -> "BenchDirectory":
        """Every bench under the benches folder, with its config."""
        from pilot.core.bench.directory import BenchDirectory

        return BenchDirectory(self.benches_dir)

    @property
    def bench_paths(self) -> list[Path]:
        """Every bench directory under the benches directory, by name."""
        return sorted(path.parent for path in self.benches_dir.glob("*/bench.toml"))

    @property
    def auto_update(self) -> "AutoUpdate":
        """The Pilot auto update."""
        from pilot.core.server.auto_update import AutoUpdate

        return AutoUpdate(self)

    @property
    def is_database_server(self) -> bool:
        """Whether this host is a database VM: a dedicated MariaDB and its Pilot agent, with no benches."""
        from pilot.config.common import CommonConfig

        return CommonConfig.read(self.benches_dir).mariadb.dedicated

    @property
    def agents(self) -> "list[AgentClient]":
        """The Pilot agents of the VMs this host manages: its database VM's, when its MariaDB is remote."""
        from pilot.config.common import CommonConfig
        from pilot.core.agent.roles.database.client import DatabaseAgentClient

        mariadb = CommonConfig.read(self.benches_dir).mariadb
        return [DatabaseAgentClient.for_config(mariadb).agent] if mariadb.remote else []

    @property
    def has_agent(self) -> bool:
        """Whether this host runs a Pilot agent, which another VM's Pilot manages it through."""
        from pilot.config.common import CommonConfig

        return bool(CommonConfig.read(self.benches_dir).agent.token_hash)

    def setup_remote_database(
        self,
        host: str,
        agent_token: str,
        port: int = 3306,
        agent_port: int = 7781,
        admin_user: str = "pilot",
        on_progress: Callable[[str], None] = lambda message: None,
        migrate: bool = False,
        delete_local_data: bool = False,
    ) -> None:
        """Move this host, with every bench on it, to a MariaDB on its own VM that Pilot manages through the
        Pilot agent. Works before the first bench exists. `migrate` copies the sites' databases there first."""
        from pilot.core.bench.remote_database import RemoteDatabaseSetup

        benches = [self.bench(path) for path, _ in self.benches.iter_configs()]
        RemoteDatabaseSetup(
            self.benches_dir,
            benches,
            host,
            agent_token,
            port,
            agent_port,
            admin_user,
            migrate,
            delete_local_data,
        ).run(on_progress)

    def bench(self, path_or_name: str | Path) -> "Bench":
        """The bench at a path, or with a name under the benches directory."""
        from pilot.core.bench import Bench

        path = Path(path_or_name).expanduser()
        if isinstance(path_or_name, str) and not path.is_absolute() and path.parent == Path("."):
            path = self.benches_dir / path
        return Bench(path)

    @property
    def ssh_keys(self) -> AuthorizedKeysStore:
        """The SSH authorized keys."""
        return AuthorizedKeysStore()


__all__ = [
    "AuthorizedKeysStore",
    "InvalidSSHKeyError",
    "LastSSHKeyError",
    "SSHKey",
    "SSHKeyAlreadyExistsError",
    "SSHKeyNotFoundError",
    "Server",
]
