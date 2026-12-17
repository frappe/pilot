from __future__ import annotations

import logging
import sys


def run() -> int:
    """Size PostgreSQL before it starts; return the exit code systemd records for the sizing unit."""
    from pilot.config.common import CommonConfig
    from pilot.core.server import Server
    from pilot.managers.database.postgres import PostgresManager

    try:
        PostgresManager(CommonConfig.read(Server().benches_dir).postgres).write_memory_sizing()
    except Exception:
        logging.exception("Could not size PostgreSQL from host memory. It starts with its last settings.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
