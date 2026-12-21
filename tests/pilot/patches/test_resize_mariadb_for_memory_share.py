from __future__ import annotations

from pathlib import Path
from unittest.mock import PropertyMock, patch

from pilot.managers.database import MariaDBManager
from pilot.patches.resize_mariadb_for_memory_share import run

_TOML = """[bench]
name = "{name}"
python = "3.14"
db_type = "mariadb"
"""


def _bench(root: Path, name: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "bench.toml").write_text(_TOML.format(name=name))


def test_a_down_server_is_resized_at_a_later_update(tmp_path: Path) -> None:
    my_cnf = tmp_path / "my.cnf"
    my_cnf.write_text("[mysqld]\n")
    root = tmp_path / "benches"
    _bench(root, "one")
    healthy = [False, True, True]

    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(MariaDBManager, "my_cnf_path", new_callable=PropertyMock, return_value=my_cnf),
        patch.object(MariaDBManager, "is_healthy", side_effect=healthy),
        patch.object(MariaDBManager, "tune_to_host") as tune,
    ):
        run(root)
        tune.assert_not_called()

        run(root)
        run(root)

    tune.assert_called_once_with()
