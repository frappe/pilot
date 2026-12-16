from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Remove the pilot-monitor and pilot-uptime timers and the pilot-uptime service. A bench's Pilot
    daemon runs the host monitor now. The timers are host-wide, so the first bench that needs it
    removes them."""
    from pilot.core.server import Server
    from pilot.internal.patch_state import is_applied, mark_applied
    from pilot.managers.systemd_user import remove_user_units

    root = Server().root
    legacy_units = [
        root / "system" / "monitor" / "pilot-monitor.timer",
        root / "system" / "uptime" / "pilot-uptime.timer",
        root / "system" / "uptime" / "pilot-uptime.service",
    ]
    for bench_dir in sorted(benches_root.glob("*")):
        if not bench_dir.is_dir() or not (bench_dir / "bench.toml").exists():
            continue
        if is_applied(bench_dir, PATCH_NAME):
            continue
        if remove_user_units(legacy_units):
            print("Removed the monitor and uptime timers.")
        mark_applied(bench_dir, PATCH_NAME)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
