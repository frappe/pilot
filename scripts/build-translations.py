"""Compile gettext catalogs with the build bench's Python environment."""

import json
import os
import sys
from pathlib import Path

from pilot.core.app.translation_assets import digest, inputs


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


if __name__ == "__main__":
    build(Path.cwd(), sys.argv[1], Path(sys.argv[2]).resolve())
