"""Prepare Frappe catalogs in CI, or install a trusted matching directory on a Pilot bench.

Run from the bench root using env/bin/python. Transfer the whole output directory.
Build on the same app revisions as the target. Install before starting the updated site.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


def digest(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def apps(bench: Path) -> set[str]:
    names = set()
    for app in (bench / "sites/apps.txt").read_text().splitlines():
        app = app.strip()
        if not app:
            continue
        if not app.isidentifier():
            raise ValueError(f"Invalid app module {app!r}")
        names.add(app)
    return names


def inputs(bench: Path) -> dict[str, str]:
    result = {}
    for app in apps(bench):
        for source in (bench / "apps" / app / app / "locale").glob("*.po"):
            if source.stem in {".", ".."}:
                raise ValueError(f"Invalid locale {source.name!r}")
            result[f"{source.stem}/LC_MESSAGES/{app}.mo"] = digest(source)
    if not result:
        raise ValueError("No translation sources found")
    return result


def build(bench: Path, output: Path) -> None:
    sources = inputs(bench)
    compiler = bench / "apps/frappe/frappe/gettext/translate.py"
    version = digest(compiler)
    output.mkdir(parents=True, exist_ok=False)
    os.environ["FRAPPE_BENCH_ROOT"] = str(output)
    from frappe.gettext.translate import compile_translations, get_mo_path

    root = output / "sites/assets/locale"
    if get_mo_path("frappe", "de") != root / "de/LC_MESSAGES/frappe.mo":
        raise ValueError("This framework version does not support a separate output directory")
    for app in sorted({Path(key).stem for key in sources}):
        compile_translations(app, force=True, verbose=False)
    if sources != inputs(bench) or version != digest(compiler):
        raise ValueError("Sources changed during compilation")
    manifest = {
        "compiler": version,
        "sources": sources,
        "catalogs": {key: digest(root / key) for key in sources},
    }
    (output / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2))
    print(f"Built {len(sources)} catalogs")


def install(bench: Path, output: Path) -> None:
    manifest = json.loads((output / "manifest.json").read_text())
    sources = inputs(bench)
    if manifest["compiler"] != digest(bench / "apps/frappe/frappe/gettext/translate.py"):
        raise ValueError("Translation compiler changed, rebuild the bundle")
    if manifest["sources"] != sources:
        raise ValueError("Translation inputs changed, rebuild the bundle")
    relative = Path("sites/assets/locale")
    installed = apps(bench)
    for file in (bench / relative).glob("*/LC_MESSAGES/*.mo"):
        if file.stem in installed and file.relative_to(bench / relative).as_posix() not in sources:
            raise ValueError(f"Review obsolete catalog before installing: {file}")
    changes = changed_catalogs(bench, output, sources, manifest["catalogs"])
    for source, target in changes:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            copy = Path(stage) / target.name
            shutil.copyfile(source, copy)
            copy.chmod(0o644)
            copy.replace(target)
    print(f"Installed {len(changes)} of {len(sources)} catalogs")


def changed_catalogs(
    bench: Path, output: Path, sources: dict[str, str], catalogs: dict[str, str]
) -> list[tuple[Path, Path]]:
    relative = Path("sites/assets/locale")
    # Validate all catalogs before publishing any of them. Use only locally derived paths.
    changes = []
    for key in sources:
        source = output / relative / key
        target = bench / relative / key
        expected = catalogs[key]
        if source.is_symlink() or digest(source) != expected:
            raise ValueError(f"Invalid catalog {key}")
        if not target.is_file() or digest(target) != expected:
            changes.append((source, target))
    return changes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "install"])
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    action = build if args.action == "build" else install
    action(Path.cwd(), args.bundle.resolve())
