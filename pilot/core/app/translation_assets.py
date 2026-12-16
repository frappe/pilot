"""Build one app's gettext catalogs in CI and install them with its prebuilt assets."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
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


def build(bench: Path, app: str, output: Path) -> None:
    sources = inputs(bench / "apps" / app, app)
    if not sources:
        raise ValueError("No translation sources found")
    output.mkdir(parents=True, exist_ok=False)
    os.environ["FRAPPE_BENCH_ROOT"] = str(output)
    from frappe.gettext.translate import compile_translations, get_mo_path

    root = output / "sites/assets/locale"
    if get_mo_path(app, "de") != root / f"de/LC_MESSAGES/{app}.mo":
        raise ValueError("This framework version does not support a separate output directory")
    compile_translations(app, force=True, verbose=False)
    manifest = {
        "compiler": digest(bench / "apps/frappe/frappe/gettext/translate.py"),
        "sources": sources,
        "catalogs": {key: digest(root / key) for key in sources},
    }
    (output / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))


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


if __name__ == "__main__":
    build(Path.cwd(), sys.argv[1], Path(sys.argv[2]).resolve())
