from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.config import AppConfig
from pilot.core.app.install_result import AppInstallResult
from pilot.core.app.repository import AppRepository
from pilot.core.app.revisions import RevisionPin
from pilot.exceptions import BenchError
from pilot.internal.command import run_command
from pilot.internal.host_resources import InstalledPackages

if TYPE_CHECKING:
    from pilot.core.app.processes import AppProcesses
    from pilot.core.bench import Bench


@dataclass
class NewAppOptions:
    """Answers fed to `make-app`'s prompts. Empty title/license/branch accept
    frappe's defaults; description, publisher and email must be non-empty."""

    title: str = ""
    description: str = ""
    publisher: str = ""
    email: str = ""
    license: str = ""
    branch: str = ""
    github_workflow: bool = False

    def __post_init__(self) -> None:
        missing = [name for name in ("description", "publisher", "email") if not getattr(self, name).strip()]
        if missing:
            raise BenchError(f"App {', '.join(missing)} cannot be blank.")

    def as_answers(self) -> str:
        """The answers for the new-app prompts, one per line."""
        answers = [
            self.title,
            self.description,
            self.publisher,
            self.email,
            self.license,
            "y" if self.github_workflow else "n",
            self.branch,
        ]
        return "\n".join(answers) + "\n"


class App:
    def __init__(self, config: AppConfig, bench: "Bench", *, staged: bool = False) -> None:
        self.config = config
        self.bench = bench
        self.is_staged = staged  # cloned outside apps/, pending validation

    @classmethod
    def from_repo(cls, bench: "Bench", repo: str, branch: str = "") -> "App":
        """Create an App from a git URL, rejecting the framework app. A listed repository
        takes its registry name, as `get-app <name>` does, so the registry finds it."""
        from pathlib import PurePosixPath

        from pilot.integrations.git.base import same_repository
        from pilot.integrations.marketplace import Marketplace

        name = PurePosixPath(repo.rstrip("/")).name
        if name.endswith(".git"):
            name = name[:-4]
        if name.replace("-", "_").lower() == "frappe":
            raise BenchError(
                "'frappe' is the base framework, not an app - it can't be added "
                "with get-app. It's set up when the bench itself is created."
            )
        listed_name = next(
            (
                entry["name"]
                for entry in Marketplace.registry()
                if same_repository(repo, entry.get("repo", ""))
            ),
            name,
        )
        return cls(AppConfig(name=listed_name, repo=repo, branch=branch), bench)

    @classmethod
    def scaffold(
        cls,
        bench: "Bench",
        app_name: str,
        options: "NewAppOptions | None" = None,
        *,
        on_progress: Callable[[str], None] = lambda message: None,
    ) -> "App":
        """Create a new Frappe app under apps/ via `make-app`, then install it.
        With `options`, `make-app`'s prompts are answered from it; without, they
        run interactively against the terminal."""
        name = cls._normalize_new_app_name(app_name)
        if not cls.is_available_on_bench(bench, app_name):
            raise BenchError(f"App '{name}' already exists in this bench.")

        args = [*bench.frappe_call, "frappe", "make-app", str(bench.apps_path), name]
        on_progress(f"Creating new app '{name}'...")
        # Answers are piped, so keep make-app quiet - its echoed prompts are noise.
        run_command(
            args,
            cwd=bench.sites_path,
            stream_output=options is None,
            stdin_text=options.as_answers() if options else None,
        )

        app = cls(AppConfig(name=name, repo="", branch=options.branch if options else ""), bench)
        on_progress(f"Installing '{name}'...")
        try:
            app._install_into_environment()
            app._register()
        except Exception:
            shutil.rmtree(app.path, ignore_errors=True)
            raise
        on_progress(f"\n'{name}' created and installed successfully.")
        return app

    @classmethod
    def is_available_on_bench(cls, bench: "Bench", app_name: str) -> bool:
        """Whether `app_name` is free to create - not registered and not on disk."""
        name = cls._normalize_new_app_name(app_name)
        return not bench.is_app_installed(name) and not (bench.apps_path / name).exists()

    @staticmethod
    def _normalize_new_app_name(app_name: str) -> str:
        """The app name as a module name; raise when it is invalid."""
        name = app_name.strip().lower().replace(" ", "_").replace("-", "_")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise BenchError(
                "App name must start with a letter and contain only lowercase "
                "letters, numbers, and underscores."
            )
        return name

    @property
    def path(self) -> Path:
        """The app directory, in staging or apps."""
        root = self.bench.staging_path if self.is_staged else self.bench.apps_path
        return root / self.config.name

    @property
    def processes(self) -> "AppProcesses":
        """The processes the app declares."""
        from pilot.core.app.processes import AppProcesses

        return AppProcesses(self)

    @property
    def installed_version(self) -> str:
        """The version pip installed for this app, read from dist-info metadata."""
        return InstalledPackages(self.bench.env_path).get_version(self.config.name)

    @property
    def _repository(self) -> AppRepository:
        """The app repository."""
        return AppRepository(self)

    @property
    def installed_hash(self) -> str:
        """The installed commit."""
        return self._repository.installed_hash

    @property
    def installed_tag(self) -> str:
        """The installed tag."""
        return self._repository.installed_tag

    @property
    def head_sha(self) -> str:
        """The commit checked out on disk, unlike installed_hash which reads dist-info."""
        return self._repository.repo.head_sha

    def run_git(self, *args: str, capture_output: bool = False) -> subprocess.CompletedProcess:
        """Run git in this checkout with the stored credential. The token stays in the
        environment, out of argv and .git/config. Check `returncode`; it does not raise."""
        return subprocess.run(
            ["git", *args],
            cwd=self.path,
            env=self._repository.git_env,
            capture_output=capture_output,
            text=True,
            check=False,
        )

    @property
    def has_source_changes(self) -> bool:
        """Uncommitted edits that published assets lack. Files the asset build rewrites do not count,
        or one server build would rule out prebuilt assets for good. Commits need no check: archives
        are found by commit, and a shallow pinned checkout reads as ahead of its upstream."""
        from pilot.core.app.prebuilt_assets import build_output_paths

        repo = self._repository.repo
        outputs = [*build_output_paths(self), f"{self.config.name}/public/app_builds"]
        build_lockfiles = self.failed_build_lockfiles
        return any(
            Path(path).name != "components.d.ts"
            and not any(path == output or path.startswith(f"{output}/") for output in outputs)
            and (path not in build_lockfiles or build_lockfiles[path] != self._content_hash(path))
            for path in repo.changed_paths
        )

    @property
    def failed_build_lockfiles(self) -> dict[str, str]:
        """Content hashes of the lockfiles that failed builds' own installs changed."""
        try:
            return json.loads(self._failed_build_lockfiles_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    @property
    def _failed_build_lockfiles_path(self) -> Path:
        """The file that records lockfiles whose build failed."""
        return self._repository.repo.git_dir / "pilot-failed-build-lockfiles.json"

    def _content_hash(self, path: str) -> str:
        """The SHA-256 of a file in the app, or an empty string."""
        file = self.path / path
        return hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else ""

    @contextlib.contextmanager
    def record_lockfiles_on_failure(self) -> Iterator[None]:
        """Record the lockfiles a failed build's installs changed, so they do not rule out
        prebuilt assets. A later edit changes the hash and counts as a change."""
        from pilot.core.app.node_packages import PACKAGE_MANAGERS
        from pilot.internal.atomic_file import exclusive_file_lock, replace_private_text_locked

        repo = self._repository.repo
        before = set(repo.changed_paths)
        try:
            yield
        except BaseException:
            lockfiles = {manager.lockfile for manager in PACKAGE_MANAGERS}
            changed = {
                path: self._content_hash(path)
                for path in repo.changed_paths
                if path not in before and Path(path).name in lockfiles and (self.path / path).is_file()
            }
            if changed:
                with exclusive_file_lock(self._failed_build_lockfiles_path):
                    recorded = self.failed_build_lockfiles | changed
                    replace_private_text_locked(self._failed_build_lockfiles_path, json.dumps(recorded))
            raise

    @property
    def has_page_islands(self) -> bool:
        """Whether the app has Frappe UI pages whose islands Frappe builds: those that name no
        island of the app's own build, as Frappe's `ui/vite/island/pages.js` reads them."""
        return any(
            page.stem == page.parent.name and self.is_frappe_built_page(json.loads(page.read_text()))
            for page in (self.path / self.config.name).glob("*/page/*/*.json")
        )

    @staticmethod
    def is_frappe_built_page(page: dict) -> bool:
        """Whether this page json is a Frappe UI page that Frappe's page-island build makes."""
        return page.get("doctype") == "Page" and page.get("type") == "Frappe UI" and not page.get("island")

    @property
    def has_studio_apps(self) -> bool:
        """Whether the app exports Studio apps: `studio/<name>/<scrubbed name>.json`."""
        return any(
            path.stem == path.parent.name.replace(" ", "_").replace("-", "_").lower()
            for path in (self.path / "studio").glob("*/*.json")
        )

    @property
    def current_branch(self) -> str:
        """The branch checked out on disk, empty when HEAD is detached."""
        return self._repository.repo.branch

    def is_on_revision(self, pin: RevisionPin) -> bool:
        """Whether the app is on the pinned revision."""
        return self._repository.is_on_revision(pin)

    def has_marketplace_update(self) -> bool:
        """Whether the marketplace has a newer release."""
        return self._repository.has_marketplace_update()

    def update_target(self) -> RevisionPin | None:
        """None for a linked checkout, which Pilot never updates."""
        return None if self.is_linked else self._repository.update_target()

    def has_migrate_changes(self, pin: RevisionPin) -> bool:
        """Whether moving to the pin changes what migrate runs."""
        return self._repository.has_migrate_changes(pin)

    @property
    def marketplace_entry(self) -> dict | None:
        """The marketplace entry of the app, if any."""
        return self._repository.marketplace_entry

    @property
    def is_marketplace(self) -> bool:
        """Whether the app comes from the marketplace."""
        return self.marketplace_entry is not None

    @property
    def existing_clone_path(self) -> Path | None:
        """An existing clone under the config or module name, if any."""
        by_config_name = self.bench.apps_path / self.config.name
        if (by_config_name / ".git").exists():
            return by_config_name
        by_module_name = self.bench.apps_path / self.module_name
        if by_module_name != by_config_name and (by_module_name / ".git").exists():
            return by_module_name
        return None

    @property
    def is_linked(self) -> bool:
        """A local checkout symlinked into apps/. Its git state belongs to the developer."""
        return self.config.is_linked

    def link(self) -> None:
        """Symlink the local checkout at config.path into apps/."""
        source = Path(self.config.path).resolve()
        if self.path.is_symlink() and self.path.resolve() == source:
            return
        if self.path.exists() or self.path.is_symlink():
            raise BenchError(f"'{self.path}' already exists - remove it before linking {source}.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.symlink_to(source, target_is_directory=True)

    def install_linked(self) -> None:
        """Link the checkout into apps/, install it into the environment, and register it."""
        self.link()
        self._install_into_environment()
        self._register()

    def ensure_bench_initialized(self) -> None:
        """Refuse an install before cloning when the bench has no environment yet."""
        if not self.bench.is_initialized:
            bench = self.bench.config.name
            raise BenchError(
                f"Bench '{bench}' is not initialised, so '{self.config.name}' cannot be installed. "
                f"Run 'pilot -b {bench} init' first."
            )

    def ensure_not_linked(self) -> None:
        """Refuse git work in, and moves of, a checkout symlinked into apps/, even
        when this App was made without its bench.toml entry."""
        paths = (self.path, self.existing_clone_path)
        symlink = next((path for path in paths if path and path.is_symlink()), None)
        if self.is_linked or symlink:
            raise BenchError(
                f"'{self.config.name}' is linked to {(symlink or self.path).resolve()}. "
                "Pull, switch branches, or check out commits in that checkout yourself."
            )

    @property
    def is_cloned(self) -> bool:
        """Whether the app is cloned."""
        if (self.path / ".git").exists():
            return True
        return self.existing_clone_path is not None

    def is_commit_hash(self, ref: str) -> bool:
        """Whether the ref looks like a commit hash."""
        return AppRepository.is_commit_hash(ref)

    def clone(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Clone into apps/, or into staging when this app is staged - nothing
        unvalidated should sit in apps/ where a bench-wide operation would pick it
        up. A tree already in apps/ is moved into staging rather than cloned again."""
        if not self.is_staged:
            on_progress(f"Cloning {self.config.name}...")
            self._repository.clone(on_progress)
            return

        shutil.rmtree(self.path, ignore_errors=True)  # leftovers from an interrupted run
        self.path.parent.mkdir(parents=True, exist_ok=True)
        apps_clone = self.existing_clone_path
        if apps_clone is not None:
            on_progress(f"'{self.config.name}' already cloned, moving it out of apps/ to validate.")
            shutil.move(str(apps_clone), str(self.path))
            return

        on_progress(f"Cloning {self.config.name}...")
        self._repository.clone(on_progress)

    def update(self, pin: RevisionPin | None = None) -> None:
        """Update the app, optionally to a pinned revision."""
        self.ensure_not_linked()
        self._repository.update(pin)

    def switch_branch(self, branch: str) -> None:
        """Switch the app to another branch."""
        self.ensure_not_linked()
        self._repository.switch_branch(branch)

    def checkout_commit(self, sha: str) -> None:
        """Check out a specific commit SHA, refetching it from origin if needed."""
        self.ensure_not_linked()
        self._repository.checkout_pinned_commit(sha)

    def clear_interrupted_checkout(self) -> None:
        """Remove what a killed git command left in the clone. No git command may run in it."""
        self.ensure_not_linked()
        self._repository.clear_interrupted_checkout()

    def return_to(self, branch: str, sha: str) -> None:
        """Go back to `sha` with `branch` tracked again, as before a branch switch. A commit
        hash or empty `branch` leaves the checkout detached, as it was."""
        if branch and not self.is_commit_hash(branch):
            self.switch_branch(branch)
        else:
            self.config.branch = branch
        self.checkout_commit(sha)

    def _pyproject(self) -> dict:
        """Parsed pyproject.toml, or an empty dict when it is missing or malformed."""
        import tomllib

        try:
            return tomllib.loads((self.path / "pyproject.toml").read_text())
        except (tomllib.TOMLDecodeError, OSError):
            return {}

    @property
    def has_dev_extra(self) -> bool:
        """Whether pyproject declares a `dev` extra, such as frappe's watchdog group."""
        return "dev" in self._pyproject().get("project", {}).get("optional-dependencies", {})

    @property
    def editable_target(self) -> str:
        """Target for `uv pip install -e`. A dev bench also pulls the app's dev extra,
        which is where frappe keeps watchdog, the reloader `--dev` refuses to start
        without. `bench.install_dev_extra = false` opts out on a bench that will never
        run the reloader."""
        config = self.bench.config
        if config.production.enabled or not config.install_dev_extra or not self.has_dev_extra:
            return str(self.path)
        return f"{self.path}[dev]"

    @property
    def module_name(self) -> str:
        """Return the importable package name, preferring pyproject.toml."""
        name = self._pyproject().get("project", {}).get("name")
        if name:
            return name.replace("-", "_")

        conventional = self.config.name.replace("-", "_")
        if (self.path / conventional / "hooks.py").exists():
            return conventional
        if self.path.is_dir():
            for child in self.path.iterdir():
                if child.is_dir() and (child / "hooks.py").exists():
                    return child.name
        return conventional

    def _skip_already_installed(
        self,
        on_progress: Callable[[str], None],
        install_dependencies: bool = False,
        skip_assets: bool = False,
    ) -> AppInstallResult:
        """Report that the app is installed, installing its dependencies when asked."""
        app = self.bench.app(self.module_name)
        dependencies = app.install_required_apps(on_progress, skip_assets) if install_dependencies else []
        on_progress(f"'{app.config.name}' already installed, skipping.")
        return AppInstallResult(app, already_installed=True, installed_dependencies=dependencies)

    def install(
        self,
        *,
        install_dependencies: bool = False,
        skip_assets: bool = False,
        commit: str = "",
        on_progress: Callable[[str], None] = lambda message: None,
        on_step: Callable[[str, str], object] = lambda key, label: None,
    ) -> AppInstallResult:
        """Pinned commit based Clone, validate, install, register, and build app assets."""
        if self.bench.is_app_installed(self.config.name):
            return self._skip_already_installed(on_progress, install_dependencies, skip_assets)

        name = self.config.name
        self.ensure_bench_initialized()
        self.ensure_not_linked()
        existing_clone = self.existing_clone_path
        self.is_staged = not self.is_marketplace
        on_step(f"download_{name}", f"Download {name}")
        if self.is_staged or existing_clone is None:
            self.clone(on_progress)

        try:
            if commit and self.installed_hash != commit:
                on_progress(f"Checking out {self.config.name} at {commit[:8]}...")
                self.checkout_commit(commit)
            dependencies = (
                self.install_required_apps(on_progress, skip_assets, on_step) if install_dependencies else []
            )
            if self.is_staged:
                # If not marketplace app run all the checks.
                self.validate()
            else:
                # If is marketplace app we still need to run compatibility checks
                self.check_compatibility()
            self.promote()
        except BenchError:
            self._undo_clone(existing_clone)
            raise

        on_step(f"python_{name}", f"Install Python packages for {name}")
        on_progress(f"Installing {self.config.name}...")

        try:
            self._install_into_environment()
            self._register()
            if not skip_assets:
                on_step(f"assets_{name}", f"Set up assets for {name}")
                on_progress(f"\nSetting up assets for {self.config.name}...")
                self._build_assets_via_env_manager()
            else:
                on_progress(f"\nSkipping assets for {self.config.name}...")
        except Exception:
            self._roll_back_install(delete_clone=existing_clone is None, on_progress=on_progress)
            raise

        self.record_branch()
        on_progress(f"\n'{self.config.name}' installed successfully.")
        return AppInstallResult(self, already_installed=False, installed_dependencies=dependencies)

    def _undo_clone(self, existing_clone: Path | None) -> None:
        """Undo the clone after a failure: delete a tree this run created, and put
        one that was already in apps/ back where it was. A working tree we did not
        create is not ours to remove."""
        if existing_clone is None:
            shutil.rmtree(self.path, ignore_errors=True)
        elif self.is_staged:
            shutil.move(str(self.path), str(existing_clone))

    def promote(self) -> "App":
        """Move the staged clone into apps and return the app there."""
        if not self.path.is_dir():
            raise BenchError(f"'{self.config.name}' was never cloned into {self.path} - nothing to install.")
        module = self.module_name
        target = self.bench.apps_path / module
        if target == self.path:
            return self
        if target.exists():
            raise BenchError(f"'{target}' already exists - remove it before installing this app.")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.path), str(target))  # a rename, unless apps/ is another filesystem
        self.config.name = module
        self.is_staged = False
        return self

    def _roll_back_install(self, *, delete_clone: bool, on_progress: Callable[[str], None]) -> None:
        """Undo a half-finished install - a registered but broken app takes the site
        down. Best effort: the caller re-raises the failure that got us here."""
        on_progress(f"\nInstall of '{self.config.name}' failed - undoing it...")
        with contextlib.suppress(Exception):
            self._deregister()
        with contextlib.suppress(Exception):
            self._pip_uninstall()
        if delete_clone:
            shutil.rmtree(self.path, ignore_errors=True)

    def install_required_apps(
        self,
        on_progress: Callable[[str], None],
        skip_assets: bool = False,
        on_step: Callable[[str, str], object] = lambda key, label: None,
    ) -> list["App"]:
        """Install the apps declared in [tool.bench.frappe-dependencies]."""
        from pilot.core.app.dependency_installer import AppDependencyInstaller

        on_step(f"dependencies_{self.config.name}", f"Install the apps {self.config.name} needs")
        return AppDependencyInstaller(self.bench, self).install(on_progress, skip_assets=skip_assets)

    def validate(self) -> None:
        """Run the app validation checks."""
        from pilot.core.app.validator import Validator

        Validator(self).validate()

    def check_compatibility(self) -> None:
        """Check this app and the bench's other apps support each other's versions.
        The marketplace vets an app's structure, but not the bench it lands on."""
        from pilot.core.app.validator.frappe_compatibility import FrappeCompatibilityCheck

        FrappeCompatibilityCheck().run(self)

    def _install_into_environment(self) -> None:
        """Install the app into the bench environment."""
        from pilot.managers.environment import PythonEnvManager

        PythonEnvManager(self.bench).install_app(self)

    def _register(self) -> None:
        """Add the app to sites/apps.txt."""
        existing = self.bench.registered_apps()
        if self.config.name not in existing:
            (self.bench.sites_path / "apps.txt").write_text("\n".join([*existing, self.config.name]) + "\n")

    def record_branch(self) -> None:
        """Persist this app's tracked branch to bench.toml so it survives a
        detached HEAD after a later commit pin (see BenchInventory.get_configured_app)."""
        if not self.config.branch or self.is_commit_hash(self.config.branch):
            return
        from pilot.config import BenchConfig

        if not BenchConfig.toml_path(self.bench.path).exists():
            return
        with BenchConfig.open(self.bench.path, mode="raw") as raw:
            self.get_toml_entry(raw)["branch"] = self.config.branch

    def set_follow_branch(self, enabled: bool) -> None:
        """Update this app to its branch tip instead of marketplace releases."""
        from pilot.config import BenchConfig

        with BenchConfig.open(self.bench.path, mode="raw") as raw:
            entry = self.get_toml_entry(raw)
            if enabled:
                entry["follow_branch"] = True
            else:
                entry.pop("follow_branch", None)
        self.config.follow_branch = enabled

    def get_toml_entry(self, raw: dict) -> dict:
        """This app's [[apps]] table in raw bench.toml data, added when missing."""
        apps = raw.setdefault("apps", [])
        entry = next((a for a in apps if a.get("name") == self.config.name), None)
        if entry is None:
            entry = {"name": self.config.name, "repo": self.config.repo, "branch": self.config.branch}
            apps.append(entry)
        return entry

    def _build_assets_via_env_manager(self) -> None:
        """Build the app's assets."""
        from pilot.managers.environment import PythonEnvManager

        PythonEnvManager(self.bench).build_assets_for_app(self)

    def ensure_removable(self) -> None:
        """Raise when the app cannot be removed."""
        if not self.path.exists():
            raise BenchError(f"App '{self.config.name}' not found in bench.")
        framework = self.bench.config.framework_app.name
        if self.config.name == framework:
            raise BenchError(f"Cannot remove the framework app '{framework}'.")

    def remove(self, force: bool = False, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Uninstall from sites, deregister, pip-uninstall, and delete the clone.
        A symlinked checkout is only unlinked."""
        from pilot.managers.python_assets import asset_build_lock, discard_previous_bundles

        self.ensure_removable()
        self._uninstall_from_all_sites(force, on_progress)
        with asset_build_lock(self.bench):
            module = self.module_name
            self._deregister()
            on_progress(f"Removing '{self.config.name}' from Python environment...")
            self._pip_uninstall()
            if self.path.is_symlink():
                on_progress(f"Unlinking {self.path}...")
                self.path.unlink()
            else:
                on_progress(f"Deleting {self.path}...")
                shutil.rmtree(self.path)
            for name in {module, self.config.name}:
                discard_previous_bundles(self.bench, name)
        on_progress(f"\n'{self.config.name}' removed from bench.")

    def _uninstall_from_all_sites(self, force: bool, on_progress: Callable[[str], None]) -> None:
        """Uninstall the app from every site that has it."""
        for site in self.bench.sites():
            if self.config.name not in site.list_apps():
                continue
            on_progress(f"Uninstalling '{self.config.name}' from site '{site.config.name}'...")
            try:
                site.uninstall_app(self, force=force)
            except Exception as e:
                if not force:
                    raise
                on_progress(f"Warning: could not cleanly uninstall from '{site.config.name}': {e}")

    def _deregister(self) -> None:
        """Remove the app from sites/apps.txt."""
        apps_txt = self.bench.sites_path / "apps.txt"
        if not apps_txt.exists():
            return
        lines = [line for line in apps_txt.read_text().splitlines() if line.strip() != self.config.name]
        apps_txt.write_text("\n".join(lines) + ("\n" if lines else ""))

    def _pip_uninstall(self) -> None:
        """Uninstall the app's Python package."""
        from pilot.managers.environment import PythonEnvManager

        PythonEnvManager(self.bench).uninstall_app(self.config.name)
