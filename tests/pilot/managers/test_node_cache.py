import json
import shutil
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pilot.core.app.node_packages import NodePackages
from pilot.exceptions import CommandError
from pilot.managers.node_cache import NodeDependencyCache
from pilot.managers.node_dependencies import NodeDependencies


@pytest.fixture
def install(tmp_path):
    source = tmp_path / "benches/source/apps/frappe"
    source.mkdir(parents=True)
    (source / "package.json").write_text('{"dependencies":{"dependency":"1.0"}}')
    (source / "yarn.lock").write_text("resolved dependencies")
    modules = source / "node_modules"
    (modules / ".bin").mkdir(parents=True)
    (modules / "dependency.js").write_text("installed dependency")
    (modules / ".bin/dependency").symlink_to(modules / "dependency.js")
    (modules / ".yarn-integrity").write_text('{"lockfileEntries":{"dependency":"resolved"}}')
    target = tmp_path / "benches/target/apps/frappe"
    target.mkdir(parents=True)
    for name in ("package.json", "yarn.lock"):
        shutil.copy2(source / name, target / name)
    cache = NodeDependencyCache(SimpleNamespace(path=tmp_path / "benches/target"))
    return source, target, cache


def capture_install(source, cache):
    (source / "node_modules/.pilot-install-key").write_text(NodeDependencies.get_key(source))
    cache.capture(source)


def test_cache_restores_between_distinct_task_processes(install, monkeypatch):
    source, target, cache = install
    capture_install(source, cache)
    for key in ("BENCH_TASK_ID", "BENCH_TASK_LAUNCH_ID", "BENCH_TASK_SECRETS_FILE", "BENCH_TASK_READY_FD"):
        monkeypatch.setenv(key, "first-task")
    monkeypatch.setenv("PILOT_NONINTERACTIVE_PRIVILEGES", "1")
    assert NodeDependencies.has_matching_install(source, NodeDependencies.get_key(source))
    for key in ("BENCH_TASK_ID", "BENCH_TASK_LAUNCH_ID", "BENCH_TASK_SECRETS_FILE", "BENCH_TASK_READY_FD"):
        monkeypatch.setenv(key, "second-task")
    assert cache.restore(target)
    assert NodeDependencies.has_matching_install(target, NodeDependencies.get_key(target))


@pytest.mark.parametrize("target_kind", ["external", "dangling", "loop", "modules"])
def test_dependency_copy_rejects_linked_installs(install, target_kind):
    source, target, _cache = install
    modules = source / "node_modules"
    if target_kind == "modules":
        moved = source / "shared-modules"
        modules.rename(moved)
        modules.symlink_to(moved, target_is_directory=True)
    else:
        targets = {
            "external": source / "package.json",
            "dangling": source / "missing",
            "loop": modules / "linked",
        }
        (modules / "linked").symlink_to(targets[target_kind])
    (modules / ".pilot-install-key").write_text(NodeDependencies.get_key(source))
    assert not NodeDependencies.copy(source, target)
    assert not (target / "node_modules").exists()


@pytest.mark.parametrize("failure", ["directory", "copy", "rename"])
def test_cache_storage_failure_preserves_completed_install(install, monkeypatch, caplog, failure):
    from pathlib import Path

    from pilot.core.bench.artifacts import BenchArtifacts

    source, target, cache = install
    key = NodeDependencies.get_key(source)
    (source / "node_modules/.pilot-install-key").write_text(key)

    def fail(*args, **kwargs):
        if failure == "copy":
            raise CommandError("No space left on device")
        raise PermissionError("Cache is read-only")

    with monkeypatch.context() as patcher:
        if failure == "directory":
            patcher.setattr(Path, "mkdir", fail)
        elif failure == "copy":
            patcher.setattr(BenchArtifacts, "copy_directory", fail)
        else:
            patcher.setattr(Path, "rename", fail)
        cache.capture(source)
    assert "Skipping Node dependency cache publication" in caplog.text
    assert NodeDependencies.has_matching_install(source, key)
    assert not (cache.root / key).exists()
    assert not list(cache.root.glob("install-*"))
    cache.capture(source)
    assert cache.restore(target)


def test_cached_install_survives_source_removal_and_skips_yarn(install):
    source, target, cache = install
    capture_install(source, cache)
    shutil.rmtree(source)
    assert cache.restore(target)
    link = target / "node_modules/.bin/dependency"
    assert link.resolve() == target / "node_modules/dependency.js"
    with patch("pilot.core.app.node_packages.run_command") as yarn:
        NodePackages(target).ensure_installed()
    yarn.assert_not_called()
    link.write_text("destination edit")
    entry = cache.root / NodeDependencies.get_key(target)
    assert (entry / "node_modules/dependency.js").read_text() == "installed dependency"


@pytest.mark.parametrize("changed", ["package.json", "yarn.lock", "environment", "ancestor-config"])
def test_changed_install_inputs_do_not_restore_cache(install, monkeypatch, changed):
    source, target, cache = install
    capture_install(source, cache)
    if changed == "environment":
        monkeypatch.setenv("YARN_IGNORE_OPTIONAL", "true")
    elif changed == "ancestor-config":
        (target.parents[1] / ".yarnrc").write_text("--ignore-optional true\n")
    else:
        file = target / changed
        file.write_text(file.read_text() + "\n")
    assert not cache.restore(target)
    assert not (target / "node_modules").exists()


@pytest.mark.parametrize("unsafe", ["hook", "external-link", "link-loop", "corrupt-integrity"])
def test_unsafe_or_corrupt_installs_are_not_reused(install, unsafe):
    source, target, cache = install
    if unsafe == "hook":
        package = json.loads((source / "package.json").read_text())
        package["scripts"] = {"postinstall": "node build.js"}
        for path in (source, target):
            (path / "package.json").write_text(json.dumps(package))
    elif unsafe == "external-link":
        (source / "node_modules/external").symlink_to(source / "package.json")
    elif unsafe == "link-loop":
        (source / "node_modules/loop").symlink_to("loop")
    capture_install(source, cache)
    if unsafe == "corrupt-integrity":
        entry = cache.root / NodeDependencies.get_key(target)
        (entry / "node_modules/.yarn-integrity").write_text("{truncated")
    assert not cache.restore(target)


@pytest.mark.parametrize("branch", ["default", "current"])
def test_cache_hit_precedes_seeding_and_current_checkout_is_not_copied_again(install, branch):
    from pilot.core.bench.cloning.bench import BenchClone

    source, target, cache = install
    capture_install(source, cache)
    (source / "package.json").write_text('{"dependencies":{"dependency":"2.0"}}')
    app = SimpleNamespace(path=source, config=SimpleNamespace(name="frappe"))
    source_bench = SimpleNamespace(path=source.parents[1], apps=lambda: [app])
    destination = SimpleNamespace(path=target.parents[1], apps_path=target.parent)
    clone = BenchClone.__new__(BenchClone)
    clone.source = source_bench
    clone.branch = branch
    clone.app_branches = {}
    with patch.object(NodeDependencies, "copy", return_value=False) as seed:
        clone.copy_dependencies(destination)
    assert NodeDependencies.has_matching_install(target, NodeDependencies.get_key(target)) == (
        branch == "default"
    )
    assert not any(call.args[1] == target for call in seed.call_args_list)
    if branch == "current":
        seed.assert_not_called()


def test_restore_marks_entry_recently_used(install):
    import os

    source, target, cache = install
    capture_install(source, cache)
    entry = cache.root / NodeDependencies.get_key(source)
    os.utime(entry, (0, 0))
    assert cache.restore(target)
    assert entry.stat().st_mtime > 0


def test_capture_prunes_entries_beyond_limit(install, monkeypatch):
    import os

    source, _target, cache = install
    stale = cache.root / ("0" * 64)
    (stale / "node_modules").mkdir(parents=True)
    os.utime(stale, (0, 0))
    monkeypatch.setattr(NodeDependencyCache, "max_entries", 1)
    capture_install(source, cache)
    assert not stale.exists()
    assert (cache.root / NodeDependencies.get_key(source)).is_dir()


def test_prebuilt_frappe_reuses_cached_dependencies(install):
    from pilot.managers.python_assets import PythonAssetBuilder

    source, target, cache = install
    capture_install(source, cache)
    builder = PythonAssetBuilder(SimpleNamespace(bench=SimpleNamespace(path=target.parents[1])))
    app = SimpleNamespace(path=target, is_linked=False)
    with patch.object(NodePackages, "install", side_effect=AssertionError("unexpected Yarn install")):
        builder.ensure_frappe_dependencies(app)
    assert NodePackages(target).is_installed
    assert (target / "node_modules/.bin/dependency").resolve() == target / "node_modules/dependency.js"


def test_release_dependencies_on_new_checkout_and_update(install, tmp_path, monkeypatch):
    from pilot.core.app import prebuilt_node
    from pilot.core.app.prebuilt_assets import PrebuiltAssets
    from pilot.exceptions import BenchError

    source, target, _ = install
    # A release runner and a production bench rarely have the same checkout depth.
    target = target.rename(tmp_path / "checkout")
    monkeypatch.setattr(prebuilt_node.subprocess, "check_output", lambda *a, **kw: "137")
    release = PrebuiltAssets(SimpleNamespace(path=target, module_name="frappe", installed_hash="test"))
    monkeypatch.setattr(PrebuiltAssets, "release_url", tmp_path.as_uri())
    archive = tmp_path / "frappe-node-test.tar.gz"
    release.node = prebuilt_node.pack(source, archive)
    assert release.install_node_dependencies()
    assert NodePackages(target).is_installed
    link = target / "node_modules/.bin/dependency"
    assert link.resolve() == target / "node_modules/dependency.js"
    (target / "yarn.lock").write_text("updated")
    assert not NodePackages(target).is_installed
    assert not release.install_node_dependencies()
    (source / "yarn.lock").write_text("updated")
    (source / "node_modules/dependency.js").write_text("updated")
    release.node = prebuilt_node.pack(source, archive)
    assert release.install_node_dependencies()
    assert link.read_text() == "updated"
    archive.write_bytes(b"damaged")
    with pytest.raises(BenchError, match="checksum"):
        release.install_node_dependencies()
    assert link.read_text() == "updated"
    archive.unlink()
    assert not release.install_node_dependencies()


def test_release_requires_matching_platform_and_internal_bins(install, monkeypatch, tmp_path):
    from pilot.core.app import prebuilt_node
    from pilot.core.app.prebuilt_assets import PrebuiltAssets
    from pilot.exceptions import BenchError

    source, target, _ = install
    monkeypatch.setattr(prebuilt_node.subprocess, "check_output", lambda *a, **kw: "137")
    release = PrebuiltAssets(SimpleNamespace(path=target, module_name="frappe", installed_hash="test"))
    monkeypatch.setattr(PrebuiltAssets, "release_url", tmp_path.as_uri())
    release.node = prebuilt_node.pack(source, tmp_path / "frappe-node-test.tar.gz")
    with (
        patch.object(prebuilt_node.platform, "machine", return_value="different"),
        patch.object(release, "_download", side_effect=AssertionError("incompatible download")),
    ):
        assert not release.install_node_dependencies()
    release.node["bins"]["node_modules/.bin/dependency"] = "../outside"
    with pytest.raises(BenchError):
        release.install_node_dependencies()
    assert not (target / "node_modules").exists()


@pytest.mark.parametrize("condition", ["clean", "missing", "modified", "no-delta", "bad-checksum"])
def test_release_updates_only_changed_files(install, tmp_path, monkeypatch, condition):
    from pilot.core.app import prebuilt_node
    from pilot.core.app.prebuilt_assets import PrebuiltAssets
    from pilot.exceptions import BenchError

    source, target, _ = install
    monkeypatch.setattr(prebuilt_node.subprocess, "check_output", lambda *a, **kw: "137")
    monkeypatch.setattr(PrebuiltAssets, "release_url", tmp_path.as_uri())
    release = PrebuiltAssets(SimpleNamespace(path=target, module_name="frappe", installed_hash="test"))
    archive = tmp_path / "frappe-node-test.tar.gz"
    delta = tmp_path / "frappe-delta-test.tar.gz"
    index = tmp_path / "cache/files.json"
    original = source / "node_modules"
    (original / "removed.js").write_text("old")
    release.node = prebuilt_node.pack(source, archive, index)
    assert "delta" not in release.node
    assert release.install_node_dependencies()
    modules = target / "node_modules"
    kept = modules / "dependency.js"
    inode = kept.stat().st_ino
    (original / "removed.js").unlink()
    (original / "new.js").write_text("added")
    for app in (source, target):
        (app / "yarn.lock").write_text("updated")
    release.node = prebuilt_node.pack(source, archive, index)
    # A later commit with the same lockfile can still update the previous release.
    release.node = prebuilt_node.pack(source, archive, index)
    assert "delta" in release.node
    if condition == "bad-checksum":
        delta.write_bytes(b"damaged")
        with pytest.raises(BenchError, match="checksum"):
            release.install_node_dependencies()
        assert (modules / "removed.js").is_file()
        assert not (modules / "new.js").exists()
        return
    if condition == "missing":
        kept.unlink()
    if condition == "modified":
        kept.write_text("different")
    if condition == "no-delta":
        delta.unlink()
    with patch.object(release, "_download", wraps=release._download) as download:
        assert release.install_node_dependencies()
    expected = [delta.name] if condition == "clean" else [delta.name, archive.name]
    assert [call.args[1].name for call in download.call_args_list] == expected
    if condition == "clean":
        assert kept.stat().st_ino == inode
    assert (modules / ".bin/dependency").read_text() == "installed dependency"
    assert (modules / "new.js").read_text() == "added"
    assert not (modules / "removed.js").exists()
    assert NodePackages(target).is_installed


@pytest.mark.parametrize("force,changed", [(True, False), (False, True)])
def test_dependency_hit_does_not_skip_source_build(install, force, changed):
    from pilot.managers.python_assets import PythonAssetBuilder

    source, target, cache = install
    capture_install(source, cache)
    builder = PythonAssetBuilder(SimpleNamespace(bench=SimpleNamespace(path=target.parents[1])))
    app = SimpleNamespace(
        module_name="frappe",
        path=target,
        is_linked=False,
        has_source_changes=changed,
        record_lockfiles_on_failure=nullcontext,
    )
    with (
        patch.object(builder, "install_prebuilt_assets") as published,
        patch.object(builder, "build_app_from_source") as compile_app,
    ):
        builder.build_app_assets(app, force=force)
    assert NodePackages(target).is_installed
    published.assert_not_called()
    compile_app.assert_called_once_with(app)


def test_interrupted_restore_never_publishes_an_install_marker(install):
    source, target, cache = install
    capture_install(source, cache)

    def interrupt(original, destination):
        destination.mkdir()
        shutil.copy2(original / ".yarn-integrity", destination)
        raise OSError("interrupted")

    with (
        patch("pilot.core.bench.artifacts.BenchArtifacts.copy_directory", side_effect=interrupt),
        pytest.raises(OSError, match="interrupted"),
    ):
        cache.restore(target)
    assert not (target / "node_modules").exists()


@pytest.mark.parametrize("reason", ["linked", "existing", "changed", "failed"])
def test_frappe_preserves_normal_dependency_install(install, reason):
    from pilot.managers.python_assets import PythonAssetBuilder

    source, target, cache = install
    capture_install(source, cache)
    builder = PythonAssetBuilder(SimpleNamespace(bench=SimpleNamespace(path=target.parents[1])))
    app = SimpleNamespace(path=target, is_linked=reason == "linked")
    if reason == "changed":
        (target / "yarn.lock").write_text("different")
    if reason == "existing":
        (target / "node_modules").mkdir()
    with patch.object(NodePackages, "install") as yarn:
        if reason == "failed":
            with patch.object(NodeDependencyCache, "restore", side_effect=OSError("copy failed")):
                builder.ensure_frappe_dependencies(app)
        else:
            builder.ensure_frappe_dependencies(app)
        yarn.assert_called_once()
