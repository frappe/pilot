from __future__ import annotations

import contextlib
import typing

from pilot._vendor.packaging.specifiers import InvalidSpecifier, SpecifierSet
from pilot._vendor.packaging.version import InvalidVersion, Version
from pilot.core.app.validator.base import bench_table, get_bench_python, module_path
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

    An app the bench has that is named in `[tool.bench.optional-frappe-dependencies]`
    is held to its range too: that is how an app supports another without
    requiring it. Pilot never installs that table.

    The ranges the other apps on the bench declare for this app are checked
    against its revision too: only the app being updated moves, so its own
    ranges alone would let whatsapp move past what CRM supports.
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
            for name, specifier in get_declared_ranges(app)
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
        """The other apps whose range for this app leaves out the revision being validated."""
        name = app.config.name
        dependents = [
            (other.config.name, specifier)
            for other in app.bench.apps()
            if other.config.name != name
            for target, specifier in _readable_ranges(other)
            if target == name
        ]
        if not dependents:
            return []
        version = self._package_version(app, name)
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
            # Nothing else reads these tables on update: VersionSpecifiersCheck
            # covers [project], and DependencyDeclarationsCheck is install-only.
            raise AppValidationError(
                f"'{app.config.name}' declares an unreadable version for '{name}' in "
                f"pyproject.toml's [tool.bench]: {specifier!r} ({exc}).\n"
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


def get_declared_ranges(app: "App") -> list[tuple[str, str]]:
    """Each app named in `frappe-dependencies` or `optional-frappe-dependencies`, with its range."""
    table = bench_table(app)
    declared = table.get("frappe-dependencies", {})
    if not isinstance(declared, dict):
        declared = {}  # DependencyDeclarationsCheck reports a malformed table on install
    optional = table.get("optional-frappe-dependencies", {})
    if not isinstance(optional, dict):
        raise AppValidationError(
            f"'{app.config.name}' has an invalid [tool.bench.optional-frappe-dependencies] in "
            f"pyproject.toml: expected a table of versions, got {type(optional).__name__}.\n"
            'Use one entry per app, e.g. whatsapp = ">=1.7.0,<2.0.0"'
        )
    return [(name, str(specifier)) for table in (declared, optional) for name, specifier in table.items()]


def _readable_ranges(app: "App") -> list[tuple[str, str]]:
    """The app's declared ranges, or none when its own validation would reject its pyproject.toml."""
    try:
        return get_declared_ranges(app)
    except AppValidationError:
        return []


def _allows(specifier: str, version: Version) -> bool:
    """Whether `version` is in `specifier`; an unreadable range is left to its own app's validation."""
    try:
        return version in SpecifierSet(specifier, prereleases=True)
    except InvalidSpecifier:
        return True
