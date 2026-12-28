from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem
TEMPLATE_REFRESH = "refresh_nginx_config"


def run(benches_root: Path) -> None:
    """Apply the decoded proxy check and the asset and upload rules in one rewrite."""
    from pilot.core.bench import Bench
    from pilot.internal.patch_state import is_applied, mark_applied
    from pilot.managers.nginx import NginxManager

    for bench_dir in sorted(benches_root.glob("*")):
        if not bench_dir.is_dir() or not (bench_dir / "bench.toml").exists():
            continue
        if is_applied(bench_dir, PATCH_NAME) and is_applied(bench_dir, TEMPLATE_REFRESH):
            continue
        bench = Bench(bench_dir)
        if bench.config.production.enabled:
            NginxManager(bench).apply_config()
        mark_applied(bench_dir, PATCH_NAME)
        mark_applied(bench_dir, TEMPLATE_REFRESH)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
