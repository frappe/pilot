from __future__ import annotations

import contextlib
import os
import subprocess
import time
from pathlib import Path

from pilot.exceptions import CommandError


def git_env(config: dict[str, str] | None = None, base: dict | None = None) -> dict:
    """Environment that carries git config for one invocation. Credentials belong here,
    never in argv (readable in /proc) or in .git/config (outlives the call)."""
    settings = {**{"protocol.ext.allow": "never"}, **(config or {})}
    entries = []
    for key, value in settings.items():
        if key.lower().endswith(".extraheader"):
            # An empty value drops headers from other config, such as a CI checkout's. Two Authorization
            # headers make GitHub answer HTTP 400.
            entries.append((key, ""))
        entries.append((key, value))
    env = dict(os.environ if base is None else base)
    env["GIT_CONFIG_COUNT"] = str(len(entries))
    for index, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


class GitRepo:
    """Git CLI wrapper with quiet read accessors."""

    def __init__(self, path: Path, config: dict[str, str] | None = None) -> None:
        self.path = Path(path)
        self.config = config or {}

    @property
    def is_cloned(self) -> bool:
        """Whether the directory holds a git repository."""
        return (self.path / ".git").exists()

    @property
    def branch(self) -> str:
        """Current branch name, or '' when detached (e.g. a tag/commit checkout)."""
        return self._text("branch", "--show-current")

    @property
    def head_sha(self) -> str:
        """The full commit SHA of HEAD."""
        return self._text("rev-parse", "HEAD")

    def get_commit_sha(self, ref: str) -> str:
        """The commit `ref` points at, or '' when this clone does not have it."""
        return self._text("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")

    @property
    def short_head(self) -> str:
        """The short commit SHA of HEAD."""
        return self._text("rev-parse", "--short", "HEAD")

    @property
    def remote_url(self) -> str:
        """The origin remote URL."""
        return self._text("remote", "get-url", "origin")

    def commit_subject(self, ref: str = "HEAD") -> str:
        """The subject line of a commit."""
        return self._text("log", "-1", "--format=%s", ref)

    def get_commit_time(self, ref: str = "HEAD") -> int:
        """Committer time of `ref` in Unix seconds, or 0 when it is missing."""
        return int(self._text("log", "-1", "--format=%ct", ref) or 0)

    @property
    def has_local_changes(self) -> bool:
        """True if the tree has uncommitted edits or commits not yet on upstream."""
        return bool(self.changed_paths) or self.has_unpushed_commits

    @property
    def changed_paths(self) -> list[str]:
        """Modified, staged and untracked paths, relative to the repository root."""
        result = self._run("status", "--porcelain", "-z")
        if result.returncode != 0:
            return []
        entries = result.stdout.split("\0")
        paths = []
        index = 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue
            paths.append(entry[3:])
            # A rename or copy names its source in the next field.
            if entry[0] in "RC":
                index += 1
        return paths

    @property
    def has_unpushed_commits(self) -> bool:
        """Whether HEAD has commits its upstream does not."""
        return self._text("rev-list", "--count", "@{u}..HEAD") not in ("", "0")

    def count(self, range_: str) -> int:
        """Number of commits in a range (e.g. 'HEAD..origin/main'); 0 on failure."""
        try:
            return int(self._text("rev-list", "--count", range_))
        except ValueError:
            return 0

    def has_commit(self, sha: str) -> bool:
        """Whether the object is already in this clone (no network)."""
        return bool(sha) and self._run("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """Whether `ancestor` is reachable from `descendant`. False when either
        commit is missing locally, so callers must fetch before trusting it."""
        return self._run("merge-base", "--is-ancestor", ancestor, descendant).returncode == 0

    def get_changed_files(self, old: str, new: str) -> list[str] | None:
        """Paths that differ between two commits, or None when either is missing locally."""
        result = self._run("diff", "--name-only", "--no-renames", "-z", old, new)
        if result.returncode != 0:
            return None
        return [path for path in result.stdout.split("\0") if path]

    def tracking_sha(self, branch: str) -> str:
        """SHA of the locally-cached remote branch tip (no network)."""
        if not branch:
            return ""
        return self._text("rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}")

    def remote_branch_sha(self, branch: str, timeout: float = 15) -> str:
        """SHA of origin's branch tip, queried live over the network, or "" when origin has no such
        branch. Raise when origin cannot be read, so a failed lookup is not mistaken for no update."""
        if not branch:
            return ""
        result = self._run("ls-remote", "origin", f"refs/heads/{branch}", timeout=timeout)
        if result.returncode != 0:
            detail = result.stderr.strip() or "git ls-remote failed or timed out"
            raise CommandError(f"Could not read branch {branch} from origin: {detail}", result.returncode)
        for line in result.stdout.splitlines():
            sha = line.split("\t", 1)[0].strip()
            if sha:
                return sha
        return ""

    def fetch(self, *refspecs: str, timeout: float | None = None) -> bool:
        """Best-effort fetch from origin; returns False instead of raising on failure."""
        self.prune_stale_temp_packs()
        return self._run("fetch", "origin", *refspecs, "--quiet", timeout=timeout).returncode == 0

    def prune_stale_temp_packs(self) -> None:
        """Drop pack files left behind by a fetch that was killed mid-transfer.

        A killed process runs no cleanup of its own, so this happens on the way
        into the next fetch rather than on the way out of the last one. The
        one-day floor is git's own staleness rule for these files, which keeps
        it clear of a fetch running right now.
        """
        cutoff = time.time() - (24 * 60 * 60)
        for temp_file in self.path.glob(".git/objects/pack/tmp_*"):
            with contextlib.suppress(OSError):
                if temp_file.stat().st_mtime < cutoff:
                    temp_file.unlink()

    def abort_merge_rebase(self) -> None:
        """Best-effort cleanup of an in-progress merge/rebase, e.g. before switching branches."""
        self._run("merge", "--abort")
        self._run("rebase", "--abort")

    def stash_all(self) -> bool:
        """Stash tracked and untracked changes; returns whether anything was stashed."""
        result = self._run("stash", "--include-untracked")
        return "No local changes" not in result.stdout

    def stash_pop(self) -> None:
        """Apply and drop the newest stash."""
        self._run("stash", "pop")

    def checkout_new_branch(self, branch: str, start_point: str) -> bool:
        """Create (or reset) `branch` to start at `start_point` and check it out."""
        return self._run("checkout", "-B", branch, start_point).returncode == 0

    @property
    def git_dir(self) -> Path:
        """The absolute path of the .git directory."""
        return Path(self._text("rev-parse", "--absolute-git-dir"))

    def set_remote_url(self, url: str) -> bool:
        """Point origin at *url*; returns False instead of raising on failure."""
        return self._run("remote", "set-url", "origin", url).returncode == 0

    @property
    def tag_at_head(self) -> str:
        """Tag pointing exactly at HEAD, or '' when HEAD isn't on a tag."""
        return self._text("describe", "--tags", "--exact-match")

    @property
    def is_shallow(self) -> bool:
        """Whether the clone is shallow."""
        return self._text("rev-parse", "--is-shallow-repository") == "true"

    @property
    def last_fetched(self) -> float | None:
        """mtime of the last fetch, or None if the repo was never fetched."""
        fetch_head = self.path / ".git" / "FETCH_HEAD"
        return fetch_head.stat().st_mtime if fetch_head.exists() else None

    def _text(self, *args: str, timeout: float | None = None) -> str:
        """Stripped stdout of a git command, or an empty string when it fails."""
        result = self._run(*args, timeout=timeout)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _run(self, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
        """Run a git command in the repository."""
        try:
            return subprocess.run(
                ["git", "-C", str(self.path), *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=git_env(self.config),
            )
        except (OSError, subprocess.SubprocessError):
            return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="")
