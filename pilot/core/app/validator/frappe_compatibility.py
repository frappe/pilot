from __future__ import annotations

import contextlib
import typing

from pilot._vendor.packaging.requirements import InvalidRequirement, Requirement
from pilot._vendor.packaging.specifiers import InvalidSpecifier, SpecifierSet
from pilot._vendor.packaging.version import InvalidVersion, Version
from pilot.core.app.validator.base import get_bench_python, module_path, read_pyproject
from pilot.core.app.validator.utils.bench_runner import run_in_bench
from pilot.exceptions import AppValidationError, BenchError

if typing.TYPE_CHECKING:
    from pilot.core.app import App



class FrappeCompatibilityCheck:
    """Check the bench actually satisfies the app versions an app declares.

    DependencyDeclarationsCheck only validates the shape of
    `[tool.bench.frappe-dependencies]`. This compares it to what is installed,
    which is what catches a new revision that needs a newer frappe than the
    bench runs. An app that declares nothing is left alone, so an app older
    than the rule still updates.

    An app the bench has that is named in `[project.optional-dependencies]`
    is held to its range too: that is how an app supports another without
    requiring it. Pilot never installs those groups, so nothing comes from PyPI.

    The ranges other apps on the bench declare for this app are checked
    against its revision too, so updating whatsapp past what CRM supports is
    caught on the whatsapp update.
    """

    version_ast_script = """
import ast, json, sys

req = json.load(sys.stdin)
path = req["path"]
try:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        tree = ast.parse(f.read(), filename=path)
except SyntaxError as exc:
    print(json.dumps({"syntax_error": f"line {exc.lineno}: {exc.msg}"}))
    sys.exit(0)
except (OSError, UnicodeDecodeError):
    print(json.dumps({"version": None}))
    sys.exit(0)

version = None
for node in tree.body:
    if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
        continue
    if any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets):
        version = str(node.value.value)
        break

print(json.dumps({"version": version}))
"""

    def run(self, app: "App") -> None:
        """Raise when the app and the other apps on the bench don't support each other's versions."""
        problems = [
            problem
            for name, specifier in get_declared_ranges(read_pyproject(app) or {})
            if (problem := self._mismatch(app, name, specifier))
        ]
        problems += self._dependent_mismatches(app)
        if problems:
            raise AppValidationError(
                f"'{app.config.name}' doesn't fit the app versions on this bench:\n"
                + "\n".join(f"  {problem}" for problem in problems)
                + f"\nUpdate the other app, or move '{app.config.name}' to a revision that "
                "fits what is installed."
            )

    def _dependent_mismatches(self, app: "App") -> list[str]:
        """The other apps whose range for this app leaves out the revision being validated.

        Without this, updating an app past what another app supports goes
        unchecked: only the app being updated has its own ranges read.
        """
        name = app.config.name
        dependents = [
            (other.config.name, specifier)
            for other in app.bench.apps()
            if other.config.name != name
            for target, specifier in _readable_ranges(other)
            if target == name
        ]
        version = self._package_version(app, name) if dependents else None
        if version is None:
            return []
        return [
            f"{dependent} supports {name} {specifier}, but this revision is {version}"
            for dependent, specifier in dependents
            if not _allows(specifier, version)
        ]

    def _mismatch(self, app: "App", name: str, specifier: str) -> str | None:
        """Why the installed `name` falls outside `specifier`, or None if it fits.

        None also means there is nothing to compare: the app isn't installed - the
        dependency installer reports that - or it states no readable version.
        """
        try:
            # Without prereleases the bench's own dev build matches nothing.
            allowed = SpecifierSet(specifier, prereleases=True)
        except InvalidSpecifier as exc:
            # Nothing else reads this table on update: VersionSpecifiersCheck
            # covers [project], and DependencyDeclarationsCheck is install-only.
            raise AppValidationError(
                f"'{app.config.name}' declares an unreadable version for '{name}' in "
                f"pyproject.toml's [tool.bench.frappe-dependencies]: {specifier!r} ({exc}).\n"
                'Use comma-separated PEP 440 ranges, e.g. frappe = ">=16.0.0,<17.0.0"'
            ) from exc

        version = self._installed_version(app, name)
        if version is None or version in allowed:
            return None
        return f"needs {name} {specifier}, but {version} is installed"

    @staticmethod
    def _installed_version(app: "App", name: str) -> Version | None:
        """The `__version__` the named app on the bench assigns at the top of its package."""
        try:
            target_app = app.bench.app(name)
        except BenchError:
            return None
        return FrappeCompatibilityCheck._package_version(target_app, name)

    @staticmethod
    def _package_version(app: "App", name: str) -> Version | None:
        """The `__version__` that `app`'s checkout assigns at the top of its package."""
        try:
            init_file = module_path(app) / "__init__.py"
            if not init_file.is_file():
                return None
        except OSError:
            return None

        bench_python = get_bench_python(app)
        data = run_in_bench(bench_python, FrappeCompatibilityCheck.version_ast_script, {"path": str(init_file)})
        if "syntax_error" in data:
            raise AppValidationError(
                f"'{name}' has syntax errors in __init__.py: {data['syntax_error']}"
            )
        version_str = data.get("version")
        if version_str is not None:
            with contextlib.suppress(InvalidVersion):
                return Version(version_str)
        return None


def get_declared_ranges(pyproject: dict) -> list[tuple[str, str]]:
    """Each app named in `frappe-dependencies` or `[project.optional-dependencies]`, with its range."""
    declared = pyproject.get("tool", {}).get("bench", {}).get("frappe-dependencies", {})
    if not isinstance(declared, dict):
        declared = {}  # DependencyDeclarationsCheck reports a malformed table on install
    required = [(name, str(specifier)) for name, specifier in declared.items()]
    return required + get_optional_ranges(pyproject)


def _readable_ranges(app: "App") -> list[tuple[str, str]]:
    """The app's declared ranges, or none when its own validation would reject its pyproject.toml."""
    try:
        return get_declared_ranges(read_pyproject(app) or {})
    except AppValidationError:
        return []


def _allows(specifier: str, version: Version) -> bool:
    """Whether `version` is in `specifier`; an unreadable range is left to its own app's validation."""
    try:
        return version in SpecifierSet(specifier, prereleases=True)
    except InvalidSpecifier:
        return True


def get_optional_ranges(pyproject: dict) -> list[tuple[str, str]]:
    """Each `[project.optional-dependencies]` entry with a version range, as (app name, range).

    An unreadable entry is skipped: VersionSpecifiersCheck reports it.
    """
    groups = pyproject.get("project", {}).get("optional-dependencies", {})
    if not isinstance(groups, dict):
        return []

    ranges = []
    for entries in groups.values():
        for entry in entries if isinstance(entries, list) else []:
            with contextlib.suppress(InvalidRequirement, TypeError):
                requirement = Requirement(entry)
                if requirement.specifier:
                    ranges.append((requirement.name.replace("-", "_"), str(requirement.specifier)))
    return ranges
