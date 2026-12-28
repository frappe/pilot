from __future__ import annotations

import os
import shutil
import tarfile
from pathlib import Path
from typing import IO, TYPE_CHECKING

from pilot.core.site.backups import ensure_free_space
from pilot.exceptions import BenchError
from pilot.internal.archive import TarArchive, UnsafeArchiveError

if TYPE_CHECKING:
    from pilot.core.site import Site


class SiteFilesArchive:
    """The `public` or `private` files archive of a Frappe backup, read in one pass so it can stream.

    Only `<site>/<part>/files/` is extracted. A symbolic link is left out: a backup holds the link and
    not its file. A hard link becomes a copy of the file it names."""

    def __init__(self, source: IO[bytes], part: str) -> None:
        self.source = source
        self.part = part

    def extract_to(self, site: Site) -> None:
        """Write the files below the site's folder for this part, each one created fresh."""
        folder = site.path / self.part / "files"
        # An operator may keep files on another disk through a link. A sandboxed workload may not.
        if folder.is_symlink() and site.bench.is_workload_sandboxed:
            raise BenchError(f"{folder} is a link. Replace it with a folder, then restore again.")
        folder.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(fileobj=self.source, mode="r|*") as archive:
                is_found = self._extract_members(archive, folder.resolve())
        except (OSError, EOFError, tarfile.TarError, UnsafeArchiveError) as error:
            raise BenchError(f"Extracting the {self.part} files failed: {error}") from error
        if not is_found:
            raise BenchError(f"The archive holds no {self.part} files.")

    def _extract_members(self, archive: tarfile.TarFile, root: Path) -> bool:
        """Extract this part's members; return whether there was any."""
        is_found = False
        while (member := archive.next()) is not None:
            # tarfile keeps every member it has read, which a site with many files makes a long list.
            archive.members.clear()  # type: ignore[attr-defined]
            path = self._path_below_files(member.name)
            if path is None:
                continue
            is_found = True
            self._extract_member(archive, member, root, root.joinpath(*path))
        return is_found

    def _extract_member(
        self, archive: tarfile.TarFile, member: tarfile.TarInfo, root: Path, target: Path
    ) -> None:
        """Write one member below the root."""
        if member.isdir():
            TarArchive.reject_symlink_in_path(root, target)
            target.mkdir(parents=True, exist_ok=True)
            return
        if target == root:
            raise UnsafeArchiveError(f"Archive holds a file in place of a folder: {member.name}")
        TarArchive.reject_symlink_in_path(root, target.parent)
        if member.isfile():
            if member.size < 0:
                raise UnsafeArchiveError(f"Archive member size is invalid: {member.name}")
            ensure_free_space(root, member.size, member.name)
            target.unlink(missing_ok=True)
            TarArchive.write_member(archive, member, root, target)
            os.utime(target, (member.mtime, member.mtime))
        elif member.islnk():
            self._copy_linked_file(member, root, target)
        else:
            print(f"Skipped {member.name}: it is not a regular file.")

    def _copy_linked_file(self, member: tarfile.TarInfo, root: Path, target: Path) -> None:
        """Copy the file a hard link names, which the archive holds before the link."""
        path = self._path_below_files(member.linkname)
        source = root.joinpath(*path) if path else None
        if source is None or source == target:
            raise UnsafeArchiveError(f"Archive link names a file outside its folder: {member.name}")
        TarArchive.reject_symlink_in_path(root, source)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)

    def _path_below_files(self, name: str) -> tuple[str, ...] | None:
        """The member's path below `<site>/<part>/files`, or None for any other member."""
        parts = TarArchive.get_safe_parts(name)
        return parts[3:] if parts[1:3] == (self.part, "files") else None
