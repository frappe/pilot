"""Install one app's gettext catalogs with its prebuilt assets."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from pathlib import Path

from pilot.exceptions import BenchError


class IncompatibleTranslations(Exception):
    """The published translations do not match the local checkout."""


def digest(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inputs(app_path: Path, app: str) -> dict[str, str]:
    if not app.isidentifier():
        raise ValueError(f"Invalid app module {app!r}")
    sources = {}
    for source in (app_path / app / "locale").glob("*.po"):
        if source.stem in {".", ".."}:
            raise ValueError(f"Invalid locale {source.name!r}")
        sources[f"{source.stem}/LC_MESSAGES/{app}.mo"] = digest(source)
    return sources


def install(bench: Path, app_path: Path, app: str, output: Path) -> None:
    try:
        _install(bench, app_path, app, output)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise BenchError(f"Invalid prebuilt translations for {app}: {error}") from error


def _install(bench: Path, app_path: Path, app: str, output: Path) -> None:
    manifest = json.loads((output / "manifest.json").read_text())
    compiler = bench / "apps/frappe/frappe/gettext/translate.py"
    if not compiler.is_file() or manifest["compiler"] != digest(compiler):
        raise IncompatibleTranslations("Translation compiler changed")
    sources = inputs(app_path, app)
    if not sources or manifest["sources"] != sources:
        raise IncompatibleTranslations("Translation sources changed")

    # Validate every catalog before publishing any. Only use locally derived paths.
    changes = []
    for key in sources:
        relative = Path("sites/assets/locale") / key
        source = output / relative
        target = bench / relative
        expected = manifest["catalogs"][key]
        if source.is_symlink() or digest(source) != expected:
            raise ValueError(f"Invalid catalog {key}")
        if not target.is_file() or digest(target) != expected:
            changes.append((source, target))

    for source, target in changes:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            copy = Path(stage) / target.name
            shutil.copyfile(source, copy)
            copy.chmod(0o644)
            copy.replace(target)
    print(f"Installed {len(changes)} of {len(sources)} catalogs")
