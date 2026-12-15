"""Frappe's optional node_modules archive, downloaded only on a compatible host."""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import tarfile
from pathlib import Path

from pilot.core.app.node_packages import YARN
from pilot.core.app.prebuilt_assets import digest
from pilot.exceptions import BenchError
from pilot.internal.archive import TarArchive
from pilot.managers.node_dependencies import NodeDependencies


def fingerprint(path: Path) -> dict | None:
    if not (path / "yarn.lock").is_file() or not (path / "package.json").is_file():
        return None
    if (
        not YARN.is_installed
        or not NodeDependencies.is_portable(path)
        or os.environ.get("NODE_ENV") == "production"
    ):
        return None
    try:
        abi = subprocess.check_output(["node", "-p", "process.versions.modules"], text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    inputs = hashlib.sha256()
    NodeDependencies.update_project_key(inputs, path, include_dependencies=True)
    return {
        "system": platform.system(),
        "machine": platform.machine(),
        "libc": list(platform.libc_ver()),
        "abi": abi,
        "inputs": inputs.hexdigest(),
    }


def pack(path: Path, archive: Path) -> dict | None:
    """Keep links out of the tar. Recreate only internal Yarn bin links on install."""
    modules = path / "node_modules"
    if not NodeDependencies.get_resolved_key(path):
        return None
    key = fingerprint(path)
    if not key:
        return None
    links = {}

    def select(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if member.name in {"node_modules/.pilot-install-key", "node_modules/.cache"}:
            return None
        if member.issym():
            link = path / member.name
            target = link.resolve(strict=True)
            if link.parent.name != ".bin" or not target.is_file():
                raise BenchError(f"Unsupported dependency link: {member.name}")
            links[member.name] = target.relative_to(modules.resolve()).as_posix()
            return None
        if member.islnk():
            raise BenchError(f"Unsupported hard link: {member.name}")
        return member

    with tarfile.open(archive, "w:gz", compresslevel=3) as tar:
        tar.add(modules, arcname="node_modules", filter=select)
    return {"key": key, "sha256": digest(archive), "bins": links}


def restore_bins(root: Path, links: dict[str, str]) -> None:
    """Validate the full link set before creating any link."""
    pending = []
    for name, relative in links.items():
        link = TarArchive.get_target(root, name)
        target = TarArchive.get_target(root / "node_modules", relative)
        if (
            not link.is_relative_to(root / "node_modules")
            or link.parent.name != ".bin"
            or not target.is_file()
        ):
            raise BenchError(f"Invalid dependency bin: {name}")
        pending.append((link, target))
    for link, target in pending:
        link.symlink_to(os.path.relpath(target, link.parent))


def install(path: Path, archive: Path, metadata: dict) -> None:
    root = archive.parent / "unpacked"
    TarArchive(archive).extract_to(root)
    modules = root / "node_modules"
    restore_bins(root, metadata["bins"])
    if not NodeDependencies.get_resolved_key(root) or fingerprint(path) != metadata["key"]:
        raise BenchError("Prebuilt Node packages do not match the checkout")
    (modules / ".pilot-install-key").write_text(NodeDependencies.get_key(path))
    from pilot.managers.python_assets import PythonAssetBuilder

    PythonAssetBuilder.publish_bundle_tree(modules, path / "node_modules")
