from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pilot.config import BenchConfig
    from pilot.managers.database import MariaDBManager

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Size the shared MariaDB again for its full memory share, live and without a restart.
    A server that is down keeps the patch pending for the next update."""
    from pilot.config import BenchConfig
    from pilot.internal.patch_state import is_applied, mark_applied
    from pilot.managers.database import MariaDBManager

    for bench_dir in sorted(benches_root.glob("*")):
        if not bench_dir.is_dir() or not (bench_dir / "bench.toml").exists():
            continue
        if is_applied(bench_dir, PATCH_NAME):
            continue
        config = BenchConfig.read(bench_dir)
        manager = MariaDBManager(config.mariadb)
        if _is_sized_by_pilot(config, manager):
            if not manager.is_healthy():
                continue
            manager.tune_to_host()
        mark_applied(bench_dir, PATCH_NAME)


def _is_sized_by_pilot(config: BenchConfig, manager: MariaDBManager) -> bool:
    """Whether Pilot writes this MariaDB server's my.cnf and unit limits."""
    from pilot.managers.platform import HostPlatform

    if config.db_type != "mariadb" or config.mariadb.existing or HostPlatform().is_macos:
        return False
    return manager.my_cnf_path.exists()


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
