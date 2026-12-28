from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pilot.managers.database import PostgresManager

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Make Pilot's PostgreSQL ask for the passwords that Frappe already sends. One PostgreSQL serves every
    bench, so the logins of all of them are checked first."""
    from pilot.config import BenchConfig
    from pilot.internal.patch_state import is_applied, mark_applied
    from pilot.managers.database import PostgresManager
    from pilot.managers.platform import HostPlatform

    if not HostPlatform().is_linux:
        return
    for bench_dir in sorted(benches_root.glob("*")):
        if not (bench_dir / "bench.toml").is_file() or is_applied(bench_dir, PATCH_NAME):
            continue
        config = BenchConfig.read(bench_dir)
        manager = PostgresManager(config.postgres)
        if config.db_type == "postgres" and not config.postgres.existing and manager.is_provisioned():
            if not manager.is_reachable():
                print(
                    "PostgreSQL is not running, so its logins were not checked. The next update tries again."
                )
                continue
            require_passwords(manager, get_site_logins(benches_root, config.postgres.port))
        mark_applied(bench_dir, PATCH_NAME)


def get_site_logins(benches_root: Path, port: int) -> dict[str, tuple[str, str, str]]:
    """Site name -> user, password and database of every site on this PostgreSQL port."""
    from pilot.core.database import read_site_config

    logins = {}
    for path in sorted(benches_root.glob("*/sites/*/site_config.json")):
        config = read_site_config(path.parents[2], path.parent.name)
        if config.get("db_type") == "postgres" and int(config.get("db_port") or port) == port:
            database = config["db_name"]
            logins[path.parent.name] = (config.get("db_user") or database, config["db_password"], database)
    return logins


def require_passwords(manager: "PostgresManager", logins: dict[str, tuple[str, str, str]]) -> None:
    """Ask for passwords, and go back when a login that works today would stop."""
    if not manager.is_password_optional:
        return
    previous = manager.host_access_path.read_text()
    manager.require_passwords()
    refused = [name for name, login in logins.items() if not manager.has_valid_login(*login)]
    if not manager.has_valid_credentials():
        refused.insert(0, "postgres.root_password")
    if refused:
        manager.write_host_access(previous)
        print(
            f"PostgreSQL still accepts local connections without a password, because these logins have a "
            f"wrong one: {', '.join(refused)}. Correct them, then replace 'trust' in "
            f"{manager.host_access_path} with 'peer' on the local lines and 'scram-sha-256' on the host lines."
        )


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
