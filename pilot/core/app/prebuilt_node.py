"""Frappe's optional node_modules archive, downloaded only on a compatible host."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import stat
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


def file_key(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise BenchError(f"Expected a regular dependency file: {path}")
    checksum = hashlib.sha256(path.read_bytes()).hexdigest() if info.st_size < 262144 else digest(path)
    return f"{info.st_mode & 0o777}:{checksum}"


def pack(path: Path, archive: Path, index: Path | None = None) -> dict | None:
    """Keep links out of the tar. Recreate only internal Yarn bin links on install."""
    if not NodeDependencies.get_resolved_key(path):
        return None
    key = fingerprint(path)
    if not key:
        return None
    links, files = pack_modules(path, archive, index is not None)
    metadata = {"key": key, "sha256": digest(archive), "bins": links}
    if index:
        saved = json.loads(index.read_text()) if index.is_file() else {}
        previous = saved.get("files", {})
        if previous == files:
            previous = saved.get("previous", {})
        else:
            index.parent.mkdir(parents=True, exist_ok=True)
            index.write_text(json.dumps({"previous": previous, "files": files}))
        if previous:
            delta = archive.with_name(archive.name.replace("frappe-node-", "frappe-delta-", 1))
            if delta != archive:
                pack_delta(path, delta, previous, files)
                metadata["delta"] = digest(delta)
    return metadata


def pack_modules(path: Path, archive: Path, index: bool) -> tuple[dict, dict]:
    modules = path / "node_modules"
    links = {}
    files: dict[str, str] = {}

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
        if index and member.isfile():
            files[member.name] = file_key(path / member.name)
        return member

    with tarfile.open(archive, "w:gz", compresslevel=3) as tar:
        tar.add(modules, arcname="node_modules", filter=select)
    return links, files


def pack_delta(path: Path, archive: Path, previous: dict, files: dict) -> None:
    """Ship changed files and a list of local files the installer must verify."""
    import io

    reuse = {}
    with tarfile.open(archive, "w:gz", compresslevel=3) as tar:
        for name, key in files.items():
            if previous.get(name) == key:
                reuse[name] = key
            else:
                tar.add(path / name, arcname=name, recursive=False)
        data = json.dumps(reuse).encode()
        info = tarfile.TarInfo("reuse.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))


def reuse_files(path: Path, root: Path) -> bool:
    """Link only verified files into the new tree. Removed files stay behind."""
    files = json.loads((root / "reuse.json").read_text())
    directories = {}
    try:
        for name, key in files.items():
            parent, _, filename = name.rpartition("/")
            if filename in ("", ".", "..") or "\0" in filename:
                raise BenchError("Invalid dependency path")
            if parent not in directories:
                parts = TarArchive.get_safe_parts(parent)
                if not parts or parts[0] != "node_modules":
                    raise BenchError("Invalid dependency directory")
                original, staged = path.joinpath(*parts), root.joinpath(*parts)
                TarArchive.reject_symlink_in_path(path, original)
                staged.mkdir(exist_ok=True, parents=True)
                directories[parent] = original, staged
            original, staged = directories[parent]
            source = original / filename
            if file_key(source) != key:
                return False
            os.link(source, staged / filename)
    except OSError:
        return False
    return True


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
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(os.path.relpath(target, link.parent))


def install(path: Path, archive: Path, metadata: dict, *, delta: bool = False) -> bool:
    root = archive.parent / "unpacked"
    TarArchive(archive).extract_to_staging(root)
    if delta and not reuse_files(path, root):
        return False
    modules = root / "node_modules"
    restore_bins(root, metadata["bins"])
    if not NodeDependencies.get_resolved_key(root) or fingerprint(path) != metadata["key"]:
        raise BenchError("Prebuilt Node packages do not match the checkout")
    with (modules / ".pilot-install-key").open("x") as stamp:
        stamp.write(NodeDependencies.get_key(path))
    from pilot.managers.python_assets import PythonAssetBuilder

    PythonAssetBuilder.publish_bundle_tree(modules, path / "node_modules")
    return True
