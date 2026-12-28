"""Tests for GitRepo against real, throwaway git repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.exceptions import CommandError
from pilot.internal.git import GitRepo


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _init_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    _git(path, "config", "user.email", "t@t.com")
    _git(path, "config", "user.name", "t")
    return path


def _commit(path: Path, message: str = "init") -> None:
    (path / "file").write_text(message)
    _git(path, "add", "file")
    _git(path, "commit", "-q", "-m", message)


def test_reads_branch_head_and_subject(tmp_path: Path) -> None:
    repo_path = _init_repo(tmp_path / "repo")
    _commit(repo_path, "first commit")
    repo = GitRepo(repo_path)

    assert repo.is_cloned is True
    assert repo.branch == "main"
    assert len(repo.head_sha) == 40
    assert repo.short_head == repo.head_sha[:7]
    assert repo.commit_subject() == "first commit"


def test_missing_repo_degrades_to_empty(tmp_path: Path) -> None:
    repo = GitRepo(tmp_path / "nope")

    assert repo.is_cloned is False
    assert repo.branch == ""
    assert repo.head_sha == ""
    assert repo.commit_subject() == ""
    assert repo.count("HEAD..origin/main") == 0
    assert repo.last_fetched is None


def test_commit_sha_resolves_branches_and_tags_but_not_missing_or_blob_refs(tmp_path: Path) -> None:
    repo_path = _init_repo(tmp_path / "repo")
    _commit(repo_path)
    _git(repo_path, "tag", "-a", "release", "-m", "release")
    repo = GitRepo(repo_path)

    assert repo.get_commit_sha("main") == repo.head_sha
    assert repo.get_commit_sha("release") == repo.head_sha
    assert repo.get_commit_sha("missing") == ""
    assert repo.get_commit_sha("HEAD:file") == ""


def test_has_local_changes_tracks_working_tree(tmp_path: Path) -> None:
    repo_path = _init_repo(tmp_path / "repo")
    _commit(repo_path)
    repo = GitRepo(repo_path)

    assert repo.has_local_changes is False
    (repo_path / "file").write_text("changed")
    assert repo.has_local_changes is True


def test_set_remote_url_and_remote_url(tmp_path: Path) -> None:
    repo_path = _init_repo(tmp_path / "repo")
    _commit(repo_path)
    _git(repo_path, "remote", "add", "origin", "https://example.com/a.git")
    repo = GitRepo(repo_path)

    assert repo.remote_url == "https://example.com/a.git"
    assert repo.set_remote_url("https://example.com/b.git") is True
    assert repo.remote_url == "https://example.com/b.git"


def test_fetch_and_count_track_new_remote_commits(tmp_path: Path) -> None:
    remote = _init_repo(tmp_path / "remote")
    _commit(remote, "base")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    _commit(remote, "newer")

    repo = GitRepo(clone)
    assert repo.fetch(repo.branch) is True
    assert repo.count("HEAD..FETCH_HEAD") == 1


def test_has_commit_and_is_ancestor_relate_two_commits(tmp_path: Path) -> None:
    repo_path = _init_repo(tmp_path / "repo")
    _commit(repo_path, "first")
    repo = GitRepo(repo_path)
    first = repo.head_sha
    _commit(repo_path, "second")
    second = repo.head_sha

    assert repo.has_commit(first) is True
    assert repo.has_commit("0" * 40) is False
    assert repo.is_ancestor(first, second) is True
    assert repo.is_ancestor(second, first) is False
    # A commit this clone has never seen can't be related either way.
    assert repo.is_ancestor("0" * 40, second) is False


def test_prune_stale_temp_packs_spares_recent_files_and_real_packs(tmp_path: Path) -> None:
    """Only a killed fetch's leftovers go; a fetch in flight and real packs stay."""
    import os
    import time

    repo_path = _init_repo(tmp_path / "repo")
    _commit(repo_path)
    pack_dir = repo_path / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    stale = pack_dir / "tmp_pack_abandoned"
    in_flight = pack_dir / "tmp_pack_running"
    real_pack = pack_dir / "pack-1234.pack"
    for path in (stale, in_flight, real_pack):
        path.write_text("x")
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    os.utime(stale, (two_days_ago, two_days_ago))
    os.utime(real_pack, (two_days_ago, two_days_ago))

    GitRepo(repo_path).prune_stale_temp_packs()

    assert not stale.exists()
    assert in_flight.exists()
    assert real_pack.exists()


def test_prune_stale_temp_packs_is_quiet_on_a_missing_repo(tmp_path: Path) -> None:
    GitRepo(tmp_path / "nope").prune_stale_temp_packs()


def _ls_remote(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode=returncode, stdout=stdout, stderr=stderr)


def test_remote_branch_sha_raises_when_origin_cannot_be_read(tmp_path: Path) -> None:
    with (
        patch.object(GitRepo, "_run", return_value=_ls_remote(128, stderr="fatal: unable to access")),
        pytest.raises(CommandError, match="unable to access"),
    ):
        GitRepo(tmp_path).remote_branch_sha("main")


def test_remote_branch_sha_is_empty_when_origin_has_no_such_branch(tmp_path: Path) -> None:
    with patch.object(GitRepo, "_run", return_value=_ls_remote(0)):
        assert GitRepo(tmp_path).remote_branch_sha("gone") == ""
