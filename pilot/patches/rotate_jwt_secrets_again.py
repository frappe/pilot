from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pilot.core.bench import Bench

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Give each Central-managed bench a new JWT secret, new site Pilot tokens and new site database
    users. The new JWT secret ends every Admin session signed with the old one. Drop the cached
    Central keys, so a key that Central has replaced is not trusted from the cache."""
    from admin.backend.internal.jwks_cache import JwksCache
    from admin.backend.internal.session import Session
    from pilot.core.bench import Bench
    from pilot.core.site.provisioning import SiteProvisioner
    from pilot.internal.patch_state import is_applied, mark_applied

    for bench_dir in sorted(benches_root.glob("*")):
        if not bench_dir.is_dir() or not (bench_dir / "bench.toml").exists():
            continue
        if is_applied(bench_dir, PATCH_NAME):
            continue
        bench = Bench(bench_dir)
        if bench.config.central.enabled:
            Session(bench).rotate_jwt_secret()
            for site in bench.sites():
                SiteProvisioner(bench, site.config.name, [], None).write_pilot_communication_config(site)
            (benches_root / JwksCache.FILENAME).unlink(missing_ok=True)
            print(f"Bench '{bench.config.name}' now has a new JWT secret.")
            rotate_site_database_users(bench)
        mark_applied(bench_dir, PATCH_NAME)


def rotate_site_database_users(bench: Bench) -> None:
    """Move each site to a new database user, and drop the old users once no worker uses them."""
    from pilot.integrations.central.metadata import retire_image_database_users_later

    if bench.config.db_type != "mariadb" or bench.config.mariadb.existing:
        print(f"Bench '{bench.config.name}' keeps its site database passwords: Pilot does not manage them.")
        return
    for site in bench.sites():
        if site.config_file.read().get("retiring_db_user"):
            print(f"Site '{site.config.name}' was not rotated: it is still retiring a database user.")
            continue
        site.rotate_database_user()
        print(f"Site '{site.config.name}' now has a new database user.")
    retire_image_database_users_later(bench)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
