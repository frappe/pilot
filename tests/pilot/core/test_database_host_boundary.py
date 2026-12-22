from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ENGINE_NAMES = frozenset(
    {
        "MariaDBManager",
        "PostgresManager",
        "DatabaseQuickActions",
        "DatabaseConfigurations",
        "make_database",
        "MariaDB",
        "PostgreSQL",
    }
)

# A path names one module; a path that ends in "/" names a package and every module in it.
# A reason in MOVES_IN_A_LATER_PHASE starts with what the module waits for.
RUNS_ON_THE_DATABASE_HOST = {
    "pilot/core/database/": "The engines, quick actions, configurations and the DatabaseHost handlers.",
    "pilot/managers/database/": "The managers of the database server and its units.",
}
HOST_LOCAL_LIFECYCLE = {
    "pilot/core/bench/initializer.py": "Provisions or verifies the database server of a new bench.",
    "pilot/internal/mariadb_startup.py": "Sizes MariaDB's memory before the server boots.",
    "pilot/internal/postgres_startup.py": "Sizes PostgreSQL's memory before the server boots.",
    "pilot/patches/": "One-off upgrades of the database server and its units on this host.",
    "pilot/integrations/central/metadata.py": "Rotates the root password of a host made from an image.",
    "admin/backend/central_bootstrap.py": "Sizes MariaDB for a host made from an image.",
    "admin/backend/api/v1/setup/database.py": "The setup wizard installs or connects the database server.",
}
MOVES_IN_A_LATER_PHASE = {
    "pilot/core/server/monitoring.py": "Log cursors: the slow log ingestion keeps a free-text watermark.",
    "pilot/core/site/__init__.py": "Restricted site accounts: rotates and drops a site's database user.",
    "pilot/core/site/commands.py": "Restricted site accounts: a temporary setup user and the site host.",
    "pilot/core/site/clone.py": "Restricted site accounts: the database host of a cloned site.",
    "pilot/core/site/clone_database.py": "Restricted site accounts: creates and drops the clone's database.",
    "pilot/core/site/backups/restore.py": "Restricted site accounts: recreates and imports a site database.",
}
ALLOWED = RUNS_ON_THE_DATABASE_HOST | HOST_LOCAL_LIFECYCLE | MOVES_IN_A_LATER_PHASE


def get_engine_names(tree: ast.AST) -> set[str]:
    """The engine names a module imports, reads as an attribute or calls."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names & ENGINE_NAMES


@pytest.fixture(scope="module")
def engine_users() -> dict[str, set[str]]:
    """Each module under pilot/ and admin/ that reaches the database engine, with the names it uses."""
    users = {}
    for package in ("pilot", "admin"):
        for path in sorted((ROOT / package).rglob("*.py")):
            if "node_modules" in path.parts:
                continue
            names = get_engine_names(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
            if names:
                users[path.relative_to(ROOT).as_posix()] = names
    return users


def is_allowed(module: str, entry: str) -> bool:
    return module.startswith(entry) if entry.endswith("/") else module == entry


def test_the_allowlist_groups_do_not_overlap() -> None:
    groups = (RUNS_ON_THE_DATABASE_HOST, HOST_LOCAL_LIFECYCLE, MOVES_IN_A_LATER_PHASE)
    assert sum(len(group) for group in groups) == len(ALLOWED)


def test_only_allowed_modules_reach_the_database_engine(engine_users: dict[str, set[str]]) -> None:
    outside = {
        module: sorted(names)
        for module, names in engine_users.items()
        if not any(is_allowed(module, entry) for entry in ALLOWED)
    }

    assert outside == {}, "Reach the database server through bench.database_host or DatabaseHost.for_config."


def test_every_allowed_module_still_needs_its_exception(engine_users: dict[str, set[str]]) -> None:
    stale = [entry for entry in ALLOWED if not any(is_allowed(module, entry) for module in engine_users)]

    assert stale == [], "Remove the allowlist entries that no longer reach the database engine."
