from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Give each Central-managed bench its own secrets in place of the ones every machine from
    its image shared: the JWT secret and site Pilot tokens, then the database root, site database,
    Pilot admin and site Administrator passwords. A first boot does the same for new machines."""
    from admin.backend.internal.session import Session
    from pilot.core.bench import Bench
    from pilot.core.site.provisioning import SiteProvisioner
    from pilot.integrations.central.metadata import rotate_image_passwords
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
            rotate_image_passwords(Bench(bench_dir))
            print(f"Bench '{bench.config.name}' now has its own secrets.")
        mark_applied(bench_dir, PATCH_NAME)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
