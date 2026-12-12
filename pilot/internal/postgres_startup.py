from __future__ import annotations

from pilot.config.common import CommonConfig
from pilot.managers.database.postgres import PostgresManager

if __name__ == "__main__":
    from pilot.core.server import Server

    PostgresManager(CommonConfig.read(Server().benches_dir).postgres).write_memory_sizing()
