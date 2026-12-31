from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.app.revisions import RevisionPin
from pilot.exceptions import BenchError, CommandError
from pilot.internal.command import run_command
from pilot.internal.validators import is_git_revision

if TYPE_CHECKING:
    from collections.abc import Callable

    from pilot.core.app import App
    from pilot.internal.git import GitRepo


# The shared history stores, one bare clone per repository, in the benches directory.
SHARED_STORES = Path(".pilot", "git-reference")


class AppRepository:
    fetch_timeout_seconds = 30
    history_margin_seconds = 24 * 60 * 60  # committer clocks drift, so history reaches a little further back
    # Changes `frappe migrate` syncs into the database, as Frappe Cloud decides a migrate deploy.
    migrate_paths = tuple(
        re.compile(pattern)
        for pattern in (
            r"\w+/patches\.txt",
            r"\w+/hooks\.py",
            r"\w+/fixtures/",
            r"\w+/\w+/custom/",
            r"frappe/geo/languages\.json",
            r"\w+/\w+/\w+/(.+)/\1\.json",
        )
    )

    def __init__(self, app: "App") -> None:
        self.app = app

    @property
    def repo(self) -> "GitRepo":
        """The git repository of the app."""
        from pilot.internal.git import GitRepo

        return GitRepo(self.app.path, self.git_config)

    @property
    def installed_hash(self) -> str:
        """Full SHA of the app's current HEAD, or '' if it can't be resolved."""
        return self.repo.head_sha

    @property
    def installed_tag(self) -> str:
        """Tag checked out exactly at HEAD, or '' if HEAD isn't on a tag."""
        return self.repo.tag_at_head

    def is_on_revision(self, pin: RevisionPin) -> bool:
        """Whether this app is currently checked out at a pinned revision."""
        if pin.kind == "tag":
            return self.installed_tag == pin.ref

        hash = self.installed_hash
        return bool(hash) and hash.startswith(pin.ref)

    def has_marketplace_update(self) -> bool:
        """Whether a newer version is available, per this app's marketplace entry."""
        pin = self.update_target()
        return pin is not None and not self.is_on_revision(pin)

    def update_target(self) -> RevisionPin | None:
        """The fixed revision this app would update to, or None (forward only). A marketplace
        app follows the registry's releases, or its branch tip with `follow_branch` or no release."""
        entry = None if self.app.config.follow_branch else self.marketplace_entry
        release = self.newest_release(entry) if entry else None
        if release is not None:
            is_newer = self._is_ahead_of_installed(release["commit"], release.get("version", ""))
            return RevisionPin.from_marketplace_release(release) if is_newer else None
        if not self.app.config.branch:
            return None
        tip = self.repo.remote_branch_sha(self.app.config.branch)
        return RevisionPin(kind="commit", ref=tip) if tip else None

    def has_migrate_changes(self, pin: RevisionPin) -> bool:
        """Whether moving to `pin` changes anything migrate syncs. True when the diff is unknown."""
        self.fetch_missing_commit(pin.ref)
        files = self.repo.get_changed_files(self.installed_hash, pin.ref)
        if files is None:
            return True
        return any(pattern.match(path) for pattern in self.migrate_paths for path in files)

    def fetch_missing_commit(self, commit: str) -> None:
        """Fetch `commit` unless it is local. A shallow clone takes it without history,
        since a plain fetch into one downloads the whole repository."""
        repo = self.repo
        if repo.has_commit(commit):
            return
        self._sync_remote_url()
        depth = ["--depth=1"] if repo.is_shallow else []
        repo.fetch(*depth, commit, timeout=self.fetch_timeout_seconds)

    @property
    def marketplace_entry(self) -> dict | None:
        """The registry entry describing this app's own repository, or None when
        the app is unlisted or its repo is a fork of a listed one."""
        from pilot.integrations.git.base import same_repository
        from pilot.integrations.marketplace import Marketplace

        entry = Marketplace.registry_by_name().get(self.app.config.name)
        if not entry or not same_repository(self.app.config.repo, entry.get("repo", "")):
            return None
        return entry

    def newest_release(self, marketplace_entry: dict) -> dict | None:
        """The newest release the registry advertises for this app's branch."""
        from pilot.integrations.marketplace import Marketplace

        return next(
            (
                release
                for release in Marketplace.releases(marketplace_entry["name"])
                if release.get("branch") == self.app.config.branch and is_git_revision(release.get("commit"))
            ),
            None,
        )

    def _is_ahead_of_installed(self, commit: str, version: str) -> bool:
        """Whether `commit` descends from HEAD. A shallow clone fetches the history it lacks
        first, since a branch can lower its version. Without proof of descent, the version
        and the commit date decide: the fetch can fail, and it cuts the history at a merge
        that has an old parent, such as a release merge."""
        installed = self.installed_hash
        if installed == commit:
            return False
        if not installed:
            return True  # HEAD is unreadable - moving to the published commit is the fix
        self.fetch_missing_commit(commit)
        repo = self.repo
        if repo.is_ancestor(installed, commit):
            return True
        if not repo.has_commit(commit) or repo.is_ancestor(commit, installed):
            return False
        if (
            repo.is_shallow
            and self.fetch_history_since(installed, commit)
            and repo.is_ancestor(installed, commit)
        ):
            return True
        return self._is_newer_than_installed(commit, version)

    def fetch_history_since(self, installed: str, commit: str) -> bool:
        """Fetch the history of `commit` back to a day before `installed` was committed,
        which can prove descent without the whole repository. False when the fetch fails."""
        since = self.repo.get_commit_time(installed) - self.history_margin_seconds
        return self.repo.fetch(f"--shallow-since=@{since}", commit, timeout=self.fetch_timeout_seconds)

    def _is_newer_than_installed(self, commit: str, version: str) -> bool:
        """The same or a newer version at a later commit. Develop releases share one version,
        and a stale registry can advertise an older commit with a higher version."""
        from pilot._vendor.packaging.version import InvalidVersion, Version

        try:
            release, installed = Version(version), Version(self.app.installed_version)
        except InvalidVersion:
            return False
        repo = self.repo
        is_later = repo.get_commit_time(commit) > repo.get_commit_time(self.installed_hash)
        return release >= installed and is_later

    @property
    def remote_url(self) -> str:
        """The clone URL, always credential-free: the token rides in git_config."""
        return self.app.config.repo

    @property
    def git_config(self) -> dict[str, str]:
        """Per-invocation git config authenticating this app's remote, if a token applies."""
        from pilot.integrations.git import auth_config_for

        return auth_config_for(self.app.bench.path, self.app.config.repo)

    @property
    def git_env(self) -> dict:
        """Environment for a git call that talks to this app's remote."""
        from pilot.internal.git import git_env

        return git_env(self.git_config)

    def get_default_branch(self) -> str:
        """The default branch of the remote."""
        import subprocess

        remote, environment = self.remote_url, self.git_env
        result = subprocess.run(
            ["git", "ls-remote", "--symref", "--", remote, "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            env=environment,
        )
        for line in result.stdout.splitlines():
            if line.startswith("ref: refs/heads/"):
                return line.split("refs/heads/")[1].split()[0]
        refs = subprocess.run(
            ["git", "ls-remote", "--heads", "--", remote],
            capture_output=True,
            text=True,
            timeout=10,
            env=environment,
        ).stdout
        for candidate in ("develop", "master", "version-16", "version-15"):
            if f"refs/heads/{candidate}" in refs:
                return candidate
        return "develop"

    @staticmethod
    def is_commit_hash(ref: str) -> bool:
        """Whether the ref looks like a commit hash."""
        import re

        return bool(re.fullmatch(r"[0-9a-f]{7,40}", ref))

    def clone_rev(self, commit: str) -> None:
        """Clone the repository at one commit."""
        if not is_git_revision(commit):
            raise BenchError(f"Not a valid commit: {commit!r}")
        # Git fetches a commit on its own only by its full SHA; a short one is found in the full history.
        if len(commit) == 40 and self.depth_flags and not self.app.path.exists():
            try:
                self.fetch_commit(commit)
                return
            except CommandError:
                shutil.rmtree(self.app.path, ignore_errors=True)

        run_command(
            ["git", "clone", *self.reference_flags, "--", self.remote_url, str(self.app.path)],
            env=self.git_env,
            stream_output=True,
        )
        try:
            run_command(["git", "-C", str(self.app.path), "checkout", commit])
        except CommandError as exc:
            shutil.rmtree(self.app.path, ignore_errors=True)
            raise BenchError(f"Commit '{commit}' not found in {self.app.config.repo}.") from exc

    def fetch_commit(self, commit: str) -> None:
        """Clone only `commit`, without its history, which a large app like erpnext cannot afford."""
        path = str(self.app.path)
        run_command(["git", "init", "--quiet", path])
        run_command(["git", "-C", path, "remote", "add", "origin", self.remote_url])
        run_command(
            ["git", "-C", path, "fetch", *self.depth_flags, "origin", commit],
            env=self.git_env,
            stream_output=True,
        )
        run_command(["git", "-C", path, "checkout", "--quiet", "FETCH_HEAD"])

    def clone(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Clone the repository on its branch or commit."""
        branch = self.app.config.branch or self.get_default_branch()
        if self.is_commit_hash(branch):
            on_progress(
                f"{self.app.config.name} is checked out at a commit with no branch; pass --branch with --commit."
            )
            self.clone_rev(branch)
        else:
            run_command(
                [
                    "git",
                    "clone",
                    f"--branch={branch}",
                    *self.depth_flags,
                    *self.reference_flags,
                    "--",
                    self.remote_url,
                    str(self.app.path),
                ],
                env=self.git_env,
                stream_output=True,
            )
            self.app.config.branch = branch

    @property
    def is_shallow(self) -> bool:
        """Whether the clone is shallow."""
        return self.repo.is_shallow

    @property
    def depth_flags(self) -> list[str]:
        """Depth arguments for a clone or a single-ref fetch. Empty on a dev install,
        where apps are checked out with their full history to work on."""
        from pilot import is_dev_build

        return [] if is_dev_build else ["--depth", "1"]

    @property
    def reference_flags(self) -> list[str]:
        """Borrow history from the server's shared store of this repository, if it keeps one.
        Dev installs only: a release bench keeps its own objects, so it does not depend on the store."""
        from pilot import is_dev_build

        store = self.app.bench.path.parent / SHARED_STORES / f"{self.app.config.name}.git"
        return ["--reference-if-able", str(store)] if is_dev_build and store.is_dir() else []

    @staticmethod
    def pack_threads() -> int:
        """The number of threads git may use to pack."""
        import os

        cpus = os.cpu_count() or 1
        # Keep git from saturating small servers.
        if cpus <= 2:
            return 1
        return max(1, cpus // 2)

    def _sync_remote_url(self) -> None:
        """Drop credentials a clone from an older version embedded in origin. The token
        now rides in git config per call, so .git/config never has to hold one."""
        from pilot.integrations.git import without_credentials

        current = self.repo.remote_url
        clean = without_credentials(current)
        if current and clean != current:
            self.repo.set_remote_url(clean)

    def update(self, pin: RevisionPin | None = None) -> None:
        """Pull the latest code or move to a pinned revision."""
        if pin is not None:
            self.checkout_pinned_target(pin)
            return

        self._sync_remote_url()
        self.repo.prune_stale_temp_packs()
        cmd = [
            "git",
            "-c",
            f"pack.threads={self.pack_threads()}",
            "-C",
            str(self.app.path),
            "fetch",
        ]
        if self.is_shallow:
            cmd.append("--depth=1")  # an app cloned before a dev install stays as it is
        cmd += ["--", "origin", self.app.config.branch]
        run_command(cmd, env=self.git_env)
        run_command(
            [
                "git",
                "-C",
                str(self.app.path),
                "reset",
                "--hard",
                f"origin/{self.app.config.branch}",
            ]
        )

    def switch_branch(self, branch: str) -> None:
        """Switch the clone to another branch."""
        if not self.app.is_cloned:
            raise BenchError(f"'{self.app.config.name}' is not cloned at {self.app.path}")

        repo = self.repo
        self._sync_remote_url()
        # A named refspec creates origin/<branch> even in a single-branch clone.
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        if not repo.fetch(*self.depth_flags, refspec, timeout=self.fetch_timeout_seconds * 10):
            raise BenchError(f"Could not fetch branch '{branch}' of '{self.app.config.name}'.")
        repo.abort_merge_rebase()
        stashed = repo.stash_all()
        if not repo.checkout_new_branch(branch, f"origin/{branch}"):
            if stashed:
                repo.stash_pop()
            raise BenchError(f"Could not switch '{self.app.config.name}' to branch '{branch}'.")
        self.app.config.branch = branch

    def checkout_pinned_target(self, pin: RevisionPin) -> None:
        """Check out the pinned tag or commit."""
        if pin.kind == "tag":
            self._sync_remote_url()
            self.repo.prune_stale_temp_packs()
            run_command(
                ["git", "-C", str(self.app.path), "fetch", *self.depth_flags, "origin", pin.ref],
                env=self.git_env,
            )
            self._checkout_pinned_ref("FETCH_HEAD")
        else:
            self.checkout_pinned_commit(pin.ref)

    def checkout_pinned_commit(self, sha: str) -> None:
        """Check out a specific commit SHA, staying on the app's configured branch."""
        if self.repo.has_commit(sha):
            self._checkout_pinned_ref(sha)
            return
        self._sync_remote_url()
        self.repo.prune_stale_temp_packs()
        try:
            run_command(
                ["git", "-C", str(self.app.path), "fetch", *self.depth_flags, "origin", sha],
                env=self.git_env,
            )
            self._checkout_pinned_ref("FETCH_HEAD")
            return
        except CommandError:
            pass
        unshallow_flag = ["--unshallow"] if self.is_shallow else []
        run_command(
            [
                "git",
                "-C",
                str(self.app.path),
                "fetch",
                *unshallow_flag,
                "--",
                "origin",
                self.app.config.branch,
            ],
            env=self.git_env,
        )
        self._checkout_pinned_ref(sha)

    def _checkout_pinned_ref(self, ref: str) -> None:
        """Land on `ref`, keeping the configured branch name attached instead of a detached HEAD.

        Stashes first, as switching branches does. Building an app's assets writes
        generated files back into its own repo - components.d.ts, yarn.lock - so
        the update after a build would find a dirty tree and git would refuse to
        check anything out. The stash is left alone on success: the revision being
        moved to is free to conflict with it, and dropping it would lose work.
        """
        if self.is_at_pinned_ref(ref):
            return
        branch = self.app.config.branch
        stashed = self.repo.stash_all()
        if branch and not self.is_commit_hash(branch) and self.repo.checkout_new_branch(branch, ref):
            return
        try:
            run_command(["git", "-C", str(self.app.path), "checkout", ref])
        except CommandError:
            if stashed:
                self.repo.stash_pop()
            raise

    def is_at_pinned_ref(self, ref: str) -> bool:
        """Check both the revision and configured branch before touching local edits."""
        branch = self.app.config.branch
        if branch and not self.is_commit_hash(branch) and self.repo.branch != branch:
            return False
        return self.repo.get_commit_sha(ref) == self.repo.head_sha != ""
