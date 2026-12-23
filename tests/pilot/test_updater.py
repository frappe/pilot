from __future__ import annotations

import io
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot import updater
from pilot.core.bench.online_update_record import online_update_lock
from pilot.exceptions import BenchError, OnlineUpdateActiveError

FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:github.com,2008:Repository/1/v0.0.103-pre-alpha</id>
    <link rel="alternate" type="text/html" href="https://github.com/frappe/pilot/releases/tag/v0.0.103-pre-alpha"/>
    <title>Release name differs from tag</title>
  </entry>
  <entry>
    <link rel="alternate" type="text/html" href="https://github.com/frappe/pilot/releases/tag/v0.0.102-pre-alpha"/>
  </entry>
</feed>"""


def test_latest_release_reads_the_newest_entry_of_the_public_feed() -> None:
    with patch.object(updater.urllib.request, "urlopen", return_value=io.BytesIO(FEED)) as urlopen:
        release = updater.latest_release()

    assert urlopen.call_args.args[0].full_url == "https://github.com/frappe/pilot/releases.atom"
    assert release == {
        "tag": "v0.0.103-pre-alpha",
        "asset_url": "https://github.com/frappe/pilot/releases/download/v0.0.103-pre-alpha/pilot.tar.gz",
    }


def test_latest_release_is_none_for_an_empty_feed() -> None:
    feed = b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
    with patch.object(updater.urllib.request, "urlopen", return_value=io.BytesIO(feed)):
        assert updater.latest_release() is None


def test_update_available_true_when_tag_differs() -> None:
    with (
        patch.object(updater.pilot, "__version__", "v0.0.1-pre-alpha"),
        patch.object(updater, "latest_release", return_value={"tag": "v0.0.2-pre-alpha", "asset_url": "x"}),
    ):
        available, latest = updater.update_available()

    assert available is True
    assert latest == "v0.0.2-pre-alpha"


def test_update_available_false_on_same_tag() -> None:
    with (
        patch.object(updater.pilot, "__version__", "v0.0.2-pre-alpha"),
        patch.object(updater, "latest_release", return_value={"tag": "v0.0.2-pre-alpha", "asset_url": "x"}),
    ):
        available, latest = updater.update_available()

    assert available is False
    assert latest == "v0.0.2-pre-alpha"


def test_update_available_false_when_no_release() -> None:
    with patch.object(updater, "latest_release", return_value=None):
        available, latest = updater.update_available()

    assert available is False
    assert latest is None


def test_perform_upgrade_routes_to_dev_when_dev_build() -> None:
    with (
        patch.object(updater.pilot, "is_dev_build", True),
        patch.object(updater, "_upgrade_dev") as dev,
        patch.object(updater, "_upgrade_release") as release,
        patch("pilot.internal.patch_runner.run_patches"),
    ):
        updater.perform_upgrade()

    dev.assert_called_once()
    release.assert_not_called()


def test_perform_upgrade_routes_to_release_when_not_dev() -> None:
    with (
        patch.object(updater.pilot, "is_dev_build", False),
        patch.object(updater, "_upgrade_dev") as dev,
        patch.object(updater, "_upgrade_release") as release,
        patch("pilot.internal.patch_runner.run_patches"),
    ):
        updater.perform_upgrade()

    release.assert_called_once()
    dev.assert_not_called()


def test_perform_upgrade_waits_for_an_online_update(tmp_path: Path) -> None:
    """The update still loads modules from the folder that an upgrade replaces."""
    with (
        patch("pilot.core.server.Server.bench_paths", [tmp_path]),
        patch.object(updater, "_upgrade_dev") as dev,
        patch.object(updater, "_upgrade_release") as release,
        online_update_lock(tmp_path),
        pytest.raises(OnlineUpdateActiveError),
    ):
        updater.perform_upgrade()

    dev.assert_not_called()
    release.assert_not_called()


def test_perform_upgrade_runs_patches_around_the_upgrade() -> None:
    calls: list[str] = []
    with (
        patch.object(updater.pilot, "is_dev_build", True),
        patch.object(updater, "_upgrade_dev", side_effect=lambda _on_progress: calls.append("upgrade")),
        patch(
            "pilot.internal.patch_runner.run_patches",
            side_effect=lambda phase, on_progress=None: calls.append(phase),
        ),
    ):
        updater.perform_upgrade()

    assert calls == ["pre_update", "upgrade", "post_update"]


def test_every_admin_restart_is_tried_and_the_failed_benches_are_named(tmp_path: Path) -> None:
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "bench.toml").write_text("")
    failure = subprocess.CalledProcessError(1, ["python"])

    with (
        patch("pilot.core.server.Server.benches_dir", tmp_path),
        patch.object(updater.subprocess, "run", side_effect=[failure, None, failure]) as run,
        pytest.raises(BenchError, match="Could not restart the admin of: a, c"),
    ):
        updater.restart_admins_with_new_code()

    assert [call.args[0][-1] for call in run.call_args_list] == [str(tmp_path / name) for name in "abc"]


def _restart_admin(tmp_path: Path, enabled: bool, active: set[str]) -> list[list[str]]:
    """Run `restart_admin` on a systemd bench against a systemctl whose is-active succeeds for `active`."""
    bench_dir = tmp_path / "one"
    bench_dir.mkdir()
    toml = f'[bench]\nname = "one"\npython = "3.14"\n\n[production]\nenabled = {str(enabled).lower()}\n'
    (bench_dir / "bench.toml").write_text(
        toml + 'process_manager = "systemd"\n\n[admin]\ndomain = "one.example.com"\n'
    )
    unit_dir = tmp_path / "user_units"
    unit_dir.mkdir()
    (unit_dir / "one-admin.service").write_text("")
    calls: list[list[str]] = []

    def systemctl(argv, **kwargs):
        calls.append(argv[2:])
        is_down = argv[2] == "is-active" and argv[3] not in active
        return subprocess.CompletedProcess(argv, 3 if is_down else 0)

    with (
        patch("pilot.managers.systemd_user.user_unit_dir", return_value=unit_dir),
        patch("pilot.managers.processes.systemd.subprocess.run", side_effect=systemctl),
        patch("pilot.managers.processes.systemd.run_command", side_effect=systemctl),
    ):
        updater.restart_admin(bench_dir)
    return [call for call in calls if call[0] != "is-active"]


@pytest.mark.parametrize(
    ("enabled", "active"),
    [(True, {"one.target", "one-admin.service"}), (False, {"one-admin.service", "one-admin.socket"})],
    ids=["production bench", "bench in its setup wizard"],
)
def test_a_running_admin_restarts_on_the_new_code(tmp_path: Path, enabled: bool, active: set[str]) -> None:
    assert _restart_admin(tmp_path, enabled, active) == [
        ["reset-failed", "one-admin.service"],
        ["restart", "one-admin.service"],
    ]


def test_a_stopped_admin_stays_stopped(tmp_path: Path) -> None:
    assert _restart_admin(tmp_path, enabled=True, active=set()) == []


def test_perform_upgrade_skips_post_update_patches_when_upgrade_fails() -> None:
    with (
        patch.object(updater.pilot, "is_dev_build", True),
        patch.object(updater, "_upgrade_dev", side_effect=RuntimeError("boom")),
        patch("pilot.internal.patch_runner.run_patches") as run_patches,
        pytest.raises(RuntimeError, match="boom"),
    ):
        updater.perform_upgrade()

    assert run_patches.call_count == 1
    assert run_patches.call_args.args[0] == "pre_update"


def _make_install(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "pilot"
    (root / "pilot").mkdir(parents=True)
    (root / "pilot" / "old.py").write_text("old")
    (root / "bench").write_text("old launcher")
    (root / "benches").mkdir()
    (root / "benches" / "data.txt").write_text("keep me")

    staging = root.with_name("pilot.update")
    (staging / "pilot").mkdir(parents=True)
    (staging / "pilot" / "new.py").write_text("new")
    (staging / "bin").mkdir()
    (staging / "bin" / "pilot").write_text("new launcher")
    (staging / "VERSION").write_text("v0.0.2-pre-alpha")
    return root, staging


def test_swap_in_prunes_stale_files_and_keeps_data(tmp_path: Path) -> None:
    root, staging = _make_install(tmp_path)

    updater._swap_in(root, staging, lambda _m: None)

    assert (root / "pilot" / "new.py").read_text() == "new"
    assert not (root / "pilot" / "old.py").exists()  # stale file pruned via whole-dir swap
    assert (root / "bin" / "pilot").read_text() == "new launcher"
    assert not (root / "bench").exists()
    assert (root / "VERSION").read_text() == "v0.0.2-pre-alpha"
    assert (root / "benches" / "data.txt").read_text() == "keep me"  # data untouched
    assert not root.with_name("pilot.backup").exists()  # backup cleaned up


def test_swap_in_rolls_back_on_failure(tmp_path: Path) -> None:
    root, staging = _make_install(tmp_path)

    real_rename = updater.os.rename

    def flaky_rename(src, dst):
        if Path(src).name == "pilot" and Path(src).parent == staging:
            raise OSError("boom")
        return real_rename(src, dst)

    with patch.object(updater.os, "rename", flaky_rename), pytest.raises(OSError):
        updater._swap_in(root, staging, lambda _m: None)

    assert (root / "pilot" / "old.py").read_text() == "old"
    assert not (root / "pilot" / "new.py").exists()
    assert (root / "bench").read_text() == "old launcher"
    assert not root.with_name("pilot.backup").exists()
    assert (root / "benches" / "data.txt").read_text() == "keep me"


def test_swap_in_keeps_backup_when_rollback_fails(tmp_path: Path) -> None:
    root, staging = _make_install(tmp_path)
    backup = root.with_name("pilot.backup")

    real_rename = updater.os.rename

    def flaky_rename(src, dst):
        src_path = Path(src)
        if src_path.name == "pilot" and src_path.parent in (staging, backup):
            raise OSError("boom")
        return real_rename(src, dst)

    with patch.object(updater.os, "rename", flaky_rename), pytest.raises(OSError):
        updater._swap_in(root, staging, lambda _m: None)

    assert (backup / "pilot" / "old.py").read_text() == "old"
