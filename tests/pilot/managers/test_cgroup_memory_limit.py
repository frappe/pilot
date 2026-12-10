from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.managers.database import postgres
from pilot.managers.database.postgres import container_memory_limit_mb

MANAGER = "user.slice/user-1000.slice/user@1000.service"
UNIT = f"{MANAGER}/app.slice/pilot-postgres.service"


def _limit(root: Path, group: str, megabytes: int | str) -> None:
    (root / group).mkdir(parents=True, exist_ok=True)
    limit = megabytes if isinstance(megabytes, str) else str(megabytes * 1024 * 1024)
    (root / group / "memory.max").write_text(f"{limit}\n")


@pytest.mark.parametrize(
    ("process_group", "limits", "expected"),
    [
        ("/", {"": 4096}, 4096),
        (f"/system.slice/docker-1.scope/{UNIT}", {"system.slice/docker-1.scope": 2048, UNIT: 512}, 2048),
        (f"/{UNIT}", {MANAGER: 3072, "user.slice": 6144}, 3072),
        (f"/{UNIT}", {"user.slice": "max"}, None),
        (
            "/user.slice/user-1000.slice/session-3.scope",
            {"user.slice/user-1000.slice/session-3.scope": 1024},
            1024,
        ),
    ],
)
def test_the_lowest_limit_at_or_above_the_user_manager_counts(
    tmp_path: Path, process_group: str, limits: dict[str, int | str], expected: int | None
) -> None:
    root = tmp_path / "cgroup"
    root.mkdir()
    for group, megabytes in limits.items():
        _limit(root, group, megabytes)
    process = tmp_path / "cgroup-entry"
    process.write_text(f"0::{process_group}\n")

    with patch.object(postgres, "CGROUP_ROOT", root), patch.object(postgres, "PROCESS_CGROUP", process):
        assert container_memory_limit_mb() == expected


def test_a_host_without_cgroup_v2_has_no_limit(tmp_path: Path) -> None:
    with (
        patch.object(postgres, "CGROUP_ROOT", tmp_path / "cgroup"),
        patch.object(postgres, "PROCESS_CGROUP", tmp_path / "missing"),
    ):
        assert container_memory_limit_mb() is None
