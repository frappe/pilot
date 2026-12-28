from __future__ import annotations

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
    from pilot.core.bench import Bench
    from pilot.core.bench.directory import BenchDirectory
    from pilot.core.server.auto_update import AutoUpdate
    from pilot.core.server.vpn import ServerVpn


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
    def vpn(self) -> "ServerVpn":
        """The VPN that the benches share."""
        from pilot.core.server.vpn import ServerVpn

        return ServerVpn(self)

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
