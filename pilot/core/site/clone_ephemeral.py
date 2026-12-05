from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.site.clone import SiteClone
from pilot.core.site.clone_database import SiteDatabaseClone
from pilot.exceptions import BenchError
from pilot.internal.atomic_file import exclusive_file_lock
from pilot.internal.private_files import PrivateFile

if TYPE_CHECKING:
    from pilot.core.site import Site

EPHEMERAL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SAFE_CONFIG_KEYS = (
    "encryption_key",
    "allow_tests",
    "throttle_user_limit",
    "developer_mode",
    "server_script_enabled",
    "db_host",
    "db_port",
    "db_socket",
)


@dataclass
class StartedClone:
    site: "Site"
    database: SiteDatabaseClone
    db_started: bool = False
    tmpfs_site_dir: Path | None = None


class EphemeralSiteCloner:
    """Fast parallel site cloning for CI test workers and migration rehearsals."""

    def __init__(
        self,
        source: "Site",
        names: list[str],
        *,
        tmpfs: bool = False,
        tmpfs_root: Path | None = None,
    ) -> None:
        self.source = source
        self.bench = source.bench
        self.names = names
        self.tmpfs = tmpfs
        self.tmpfs_root = tmpfs_root

    @staticmethod
    def default_tmpfs_root(bench) -> Path:
        """Per-user tmpfs root for a bench's ephemeral SQLite databases."""
        return Path("/dev/shm") / f"pilot-ephemeral-sites-{os.getuid()}" / bench.config.name

    @classmethod
    def find_tmpfs_db_dir(cls, site: "Site") -> Path | None:
        """Return the Pilot-owned tmpfs site dir linked by `site/db`, if any."""
        db_dir = site.path / "db"
        if not db_dir.is_symlink():
            return None
        root = cls.default_tmpfs_root(site.bench)
        if not root.exists():
            return None
        resolved_root = root.resolve()
        target = db_dir.resolve()
        if target.is_relative_to(resolved_root) and target.parent != resolved_root:
            return target.parent
        return None

    @staticmethod
    def ensure_private_dir(path: Path) -> None:
        """Create a 0700 directory if absent, and verify it is a real dir owned by us."""
        if not path.exists() and not path.is_symlink():
            path.mkdir(mode=0o700)
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            raise BenchError(f"Refusing to use non-directory tmpfs path: {path}")
        if info.st_uid != os.geteuid():
            raise BenchError(f"Refusing to use tmpfs path not owned by current user: {path}")
        if info.st_mode & 0o077:
            raise BenchError(f"Refusing to use group/world-accessible tmpfs path: {path}")

    @staticmethod
    def validate_name(name: str, label: str) -> None:
        if not EPHEMERAL_NAME_RE.match(name) or ".." in name:
            raise BenchError(f"Invalid {label} site name '{name}'.")

    def validate(self) -> None:
        """Verify source site, engine support, flags, and target names before creating anything."""
        if not self.names:
            raise BenchError("At least one target site name is required.")
        if not self.source.exists:
            raise BenchError("Source site does not exist.")
        if self.source.db_type not in ("mariadb", "sqlite"):
            raise BenchError("Ephemeral cloning supports MariaDB and SQLite sites.")
        if self.tmpfs and self.source.db_type != "sqlite":
            raise BenchError("--tmpfs is only supported for SQLite sites.")
        self.validate_name(self.source.config.name, "source")
        self.validate_targets()

    def validate_targets(self) -> None:
        """Verify target names are valid, unique, and do not already exist."""
        seen: set[str] = set()
        for name in self.names:
            self.validate_name(name, "ephemeral")
            if name in seen or name == self.source.config.name:
                raise BenchError(f"Duplicate or self-referential target site '{name}'.")
            if (self.bench.sites_path / name).exists():
                raise BenchError(f"Destination site directory already exists: {name}")
            seen.add(name)

    def run(self, on_progress: Callable[[str], None] = print) -> list["Site"]:
        """Clone the source site into every target in parallel; roll back all targets on failure."""
        self.validate()
        original = json.loads((self.source.path / "site_config.json").read_text())
        if self.source.db_type == "sqlite":
            tmpfs_root = self.resolve_tmpfs_root()
            on_progress(
                f"Cloning SQLite site '{self.source.config.name}' to {len(self.names)} ephemeral site(s)..."
            )
            return self.run_parallel(
                original,
                "sqlite",
                lambda database: database.sqlite(original, tmpfs_root=tmpfs_root),
                on_progress,
            )
        on_progress(
            f"Dumping '{self.source.config.name}' once and cloning to {len(self.names)} MariaDB site(s)..."
        )
        with tempfile.TemporaryDirectory(prefix=".pilot-clone-dump-", dir=self.bench.path) as tmp_dir:
            dump_path = Path(tmp_dir) / "source.sql"
            SiteDatabaseClone.dump_mariadb_to_file(original, self.bench, dump_path)
            return self.run_parallel(
                original,
                "mariadb",
                lambda database: database.restore_mariadb_from_file(dump_path),
                on_progress,
            )

    def resolve_tmpfs_root(self) -> Path | None:
        """Prepare and verify the private tmpfs directory when `--tmpfs` is requested."""
        if not self.tmpfs:
            return None
        if self.tmpfs_root is not None:
            self.ensure_private_dir(self.tmpfs_root)
            return self.tmpfs_root
        shm = Path("/dev/shm")
        if not (shm.is_dir() and os.access(shm, os.W_OK)):
            raise BenchError("/dev/shm is not available or writable for --tmpfs cloning.")
        user_root = shm / f"pilot-ephemeral-sites-{os.getuid()}"
        self.ensure_private_dir(user_root)
        bench_root = user_root / self.bench.config.name
        self.ensure_private_dir(bench_root)
        return bench_root

    def run_parallel(
        self,
        original: dict,
        db_type: str,
        restore: Callable[[SiteDatabaseClone], Path | None],
        on_progress: Callable[[str], None],
    ) -> list["Site"]:
        """Run per-target clones concurrently and roll back every created target if any fails."""
        started: list[StartedClone] = []
        state_lock = threading.Lock()
        max_workers = min(len(self.names), max(os.cpu_count() or 2, 2))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(self.create_target, name, original, db_type, restore, started, state_lock)
                for name in self.names
            ]
            sites: list["Site"] = []
            error: BaseException | None = None
            for future in futures:
                try:
                    sites.append(future.result())
                except BaseException as failure:
                    if error is None:
                        error = failure
                    else:
                        error.add_note(f"Additional clone failure: {failure}")
            if error is not None:
                self.rollback(started, error, on_progress)
                raise error
            return sites

    def create_target(
        self,
        name: str,
        original: dict,
        db_type: str,
        restore: Callable[[SiteDatabaseClone], Path | None],
        started: list[StartedClone],
        state_lock: threading.Lock,
    ) -> "Site":
        """Create one ephemeral target site under its per-site lock."""
        with exclusive_file_lock(self.bench.path.parent / f"clone-site-{name}"):
            site = self.bench.site(name)
            if site.path.exists():
                raise BenchError(f"Destination site directory already exists: {name}")
            config = self.build_config(original, db_type)
            database = SiteDatabaseClone(self.source, site, config)
            site.path.mkdir(mode=0o700)
            entry = StartedClone(site=site, database=database)
            with state_lock:
                started.append(entry)
            PrivateFile(site.path / "site_config.json").write_text(json.dumps(config, indent=1))
            SiteClone.copy_site_files(self.source.path, site.path)
            entry.db_started = True
            entry.tmpfs_site_dir = restore(database)
            return site

    def rollback(
        self,
        started: list[StartedClone],
        error: BaseException,
        on_progress: Callable[[str], None],
    ) -> None:
        """Remove every database, tmpfs directory, and site directory created before the failure."""
        for entry in started:
            db_clean = True
            if entry.db_started:
                try:
                    entry.database.cleanup()
                except Exception as cleanup_error:
                    db_clean = False
                    error.add_note(f"Clone cleanup failed for {entry.site.config.name}: {cleanup_error}")
                    on_progress(f"Clone cleanup failed for {entry.site.config.name}: {cleanup_error}")
            if entry.tmpfs_site_dir is not None:
                shutil.rmtree(entry.tmpfs_site_dir, ignore_errors=True)
            if db_clean and entry.site.path.exists():
                shutil.rmtree(entry.site.path, ignore_errors=True)

    def build_config(self, original: dict, db_type: str) -> dict:
        """Build a clean ephemeral site_config.json without source identity or Pilot auth secrets."""
        database = f"_{secrets.token_hex(8)}"
        config: dict = {
            "db_type": db_type,
            "db_name": database,
            "pause_scheduler": 1,
            "mute_emails": 1,
        }
        for key in SAFE_CONFIG_KEYS:
            if key in original:
                config[key] = original[key]
        if db_type == "mariadb":
            from pilot.managers.database import MariaDBManager

            settings = self.bench.config.mariadb
            config["db_user"] = database
            config["db_password"] = secrets.token_urlsafe(24)
            config.setdefault("db_host", MariaDBManager(settings).site_host)
            config.setdefault("db_port", settings.port)
        return config
