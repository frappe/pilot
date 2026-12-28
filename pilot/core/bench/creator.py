from __future__ import annotations

import socket
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.bench.directory import BenchDirectory
from pilot.exceptions import BenchAlreadyExistsError, BenchError
from pilot.internal.validators import validate_branch_name

if TYPE_CHECKING:
    from pilot.config import BenchConfig
    from pilot.core.bench import Bench


class BenchCreator:
    """Creates a bench. Host-shared settings (MariaDB/Postgres server, ACME
    email, admin JWKS trust) live in common_config.toml. Database credentials
    are generated at `pilot init`, not here - see BenchInitializer."""

    def __init__(
        self,
        target_directory: Path,
        name: str,
        process_manager: str = "",
        admin_domain: str = "",
        admin_tls: bool | None = None,
        db_type: str = "mariadb",
        admin_password: str = "",
        frappe_branch: str | None = None,
        configure: Callable[["BenchConfig"], None] | None = None,
    ) -> None:
        self.target_directory = target_directory
        self.name = name
        self.process_manager = process_manager
        self.admin_domain = admin_domain
        self.admin_tls = admin_tls
        self.db_type = db_type
        self.admin_password = admin_password
        self.frappe_branch = frappe_branch
        self.configure = configure

    def run(self, on_progress: Callable[[str], None] = lambda message: None) -> "Bench":
        """Create the bench under a lock on its directory and return it."""
        from pilot.internal.atomic_file import exclusive_file_lock

        self.target_directory.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(self.target_directory.parent / "bench-creation"):
            return self.create(on_progress)

    def create(self, on_progress: Callable[[str], None]) -> "Bench":
        """Write bench.toml with free ports and initial settings, and return the bench."""
        from pilot.config import BenchConfig
        from pilot.core.bench import Bench

        bench_toml = self.target_directory / "bench.toml"
        if bench_toml.exists():
            raise BenchAlreadyExistsError(f"Bench '{self.name}' already exists.")

        if self.frappe_branch is not None:
            if not self.frappe_branch:
                raise BenchError("Frappe branch must not be empty.")
            if error := validate_branch_name(self.frappe_branch):
                raise BenchError(error)

        benches_dir = self.target_directory.parent
        if not benches_dir.exists():
            on_progress(f"Creating benches directory at {benches_dir}")
            benches_dir.mkdir(parents=True, exist_ok=True)

        on_progress(f"Creating bench directory: {self.target_directory}")
        self.target_directory.mkdir(parents=True, exist_ok=True)

        offset = self._pick_port_offset(self.target_directory)
        on_progress("Writing bench.toml")
        settings = self._initial_settings()
        config = BenchConfig.from_flat(self.name, settings, port_offset=offset, benches_root=benches_dir)
        if self.configure:
            self.configure(config)
        config.write(self.target_directory)

        admin_port = BenchConfig.default_ports()["admin.port"] + offset
        on_progress(f"\nBench '{self.name}' created at {self.target_directory}")
        if not self.admin_password:
            on_progress(f"\nGenerated admin password: {settings['admin_password']}")
            on_progress("  Change it any time with 'pilot set-admin-password'.")
        on_progress("\nNext step:")
        on_progress("  pilot start")
        on_progress(f"  Then open the sign-in link it prints for http://localhost:{admin_port}.")

        return Bench(self.target_directory)

    def _initial_settings(self) -> dict:
        """The initial admin, worker and production settings."""
        import secrets

        from pilot.managers.platform import HostPlatform

        settings = {
            "admin_enabled": True,
            "admin_password": self.admin_password or secrets.token_urlsafe(12),
            "admin_domain": self.admin_domain,
            # admin.tls is a per-bench choice, not inherited from siblings.
            "admin_tls": bool(self.admin_tls),
            "db_type": self.db_type,
            "lite_mode_enabled": True,
        }
        if self.frappe_branch is not None:
            settings["app_branch"] = self.frappe_branch
        if self.process_manager:
            settings["production_process_manager"] = self.process_manager
        # Only a new bench is sandboxed, and only systemd runs the sandbox. A bench made before keeps no setting.
        process_manager = self.process_manager or HostPlatform.native_process_manager
        settings["production_sandbox"] = process_manager == "systemd"
        return settings

    def _pick_port_offset(self, bench_path: Path) -> int:
        """Pick the first base-port offset unused by configs or live processes."""
        from pilot.config import BenchConfig
        from pilot.config.common import CommonConfig

        defaults = BenchConfig.default_ports()
        bases = [*defaults.values(), defaults["admin.port"] + 1]
        used = {
            port
            for _, config in BenchDirectory.siblings_of(bench_path).iter_configs()
            for port in self.get_configured_ports(config)
        }
        if tunnel := CommonConfig.read(bench_path.parent).vpn.wireguard:
            used.update(tunnel.ports)

        offset = 0
        while self.has_ports_in_use(bases, used, offset):
            offset += 1
        return offset

    @staticmethod
    def get_configured_ports(config) -> set[int]:
        """Every port a bench config uses."""
        return {
            config.http_port,
            config.socketio_port,
            config.redis.cache_port,
            config.redis.queue_port,
            config.admin.port,
            config.admin.port + 1,
        }

    def has_ports_in_use(self, bases: list[int], used: set[int], offset: int) -> bool:
        """Whether any port at this offset is taken by a bench or a live listener."""
        candidates = {base + offset for base in bases}
        return bool(candidates & used) or any(self._port_is_live(port) for port in candidates)

    @staticmethod
    def _port_is_live(port: int) -> bool:
        """Whether something listens on the local port."""
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            return False
