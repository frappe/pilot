from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Install the MariaDB boot sizing on each bench that owns MariaDB."""
    from pilot.config import BenchConfig
    from pilot.internal.patch_state import is_applied, mark_applied
    from pilot.managers.database.mariadb import MariaDBManager
    from pilot.managers.platform import HostPlatform

    if not HostPlatform().is_linux:
        return
    for bench_dir in sorted(benches_root.glob("*")):
        if not (bench_dir / "bench.toml").is_file() or is_applied(bench_dir, PATCH_NAME):
            continue
        config = BenchConfig.read(bench_dir)
        # A server on another host is sized there. A host that moved to one may still hold its old local data.
        # An unassigned host has no server to size.
        mariadb = config.mariadb
        if config.db_type == "mariadb" and not (mariadb.existing or mariadb.remote or mariadb.unassigned):
            manager = MariaDBManager(config.mariadb)
            if manager.is_provisioned():
                manager.memory.install_existing()
        mark_applied(bench_dir, PATCH_NAME)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
