from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Size Pilot's PostgreSQL from host memory. One PostgreSQL serves every bench, so the
    first bench writes the settings. Nothing is restarted: they apply at PostgreSQL's next start."""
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
            manager.write_memory_sizing()
            print("Sized PostgreSQL from host memory; it applies at the next PostgreSQL restart.")
        mark_applied(bench_dir, PATCH_NAME)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
