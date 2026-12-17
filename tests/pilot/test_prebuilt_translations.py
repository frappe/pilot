import json

import pytest

from pilot.core.app import translation_assets
from pilot.exceptions import BenchError


@pytest.fixture
def catalogs(tmp_path):
    bench = tmp_path / "bench"
    bundle = tmp_path / "bundle"
    (bench / "sites").mkdir(parents=True)
    (bench / "sites/apps.txt").write_text("frappe\n")
    app = bench / "apps/frappe/frappe"
    compiler = app / "gettext/translate.py"
    compiler.parent.mkdir(parents=True)
    compiler.write_text("compiler")
    (app / "locale").mkdir()
    for locale in ("hi", "fr"):
        (app / f"locale/{locale}.po").write_text(locale)
    sources = translation_assets.inputs(app.parent, "frappe")
    catalogs = {}
    for key in sources:
        mo = bundle / "sites/assets/locale" / key
        mo.parent.mkdir(parents=True)
        mo.write_text("compiled")
        catalogs[key] = translation_assets.digest(mo)
    manifest = {"compiler": translation_assets.digest(compiler), "sources": sources, "catalogs": catalogs}
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    def install(bench, bundle):
        translation_assets.install(bench, app.parent, "frappe", bundle)

    return bench, bundle, install


def test_install_preserves_matching_files_and_other_apps(catalogs):
    bench, bundle, install = catalogs
    install(bench, bundle)
    root = bench / "sites/assets/locale/hi/LC_MESSAGES"
    target = root / "frappe.mo"
    before = target.stat()
    (root / "other.mo").write_text("existing")
    install(bench, bundle)
    assert target.read_text() == "compiled"
    assert target.stat().st_ino == before.st_ino
    assert (root / "other.mo").read_text() == "existing"


@pytest.mark.parametrize("changed", ["compiler", "source", "catalog"])
def test_install_rejects_mismatches_before_publishing(catalogs, changed):
    bench, bundle, install = catalogs
    path = {
        "compiler": bench / "apps/frappe/frappe/gettext/translate.py",
        "source": bench / "apps/frappe/frappe/locale/fr.po",
        "catalog": bundle / "sites/assets/locale/fr/LC_MESSAGES/frappe.mo",
    }[changed]
    path.write_text("changed")
    with pytest.raises(BenchError if changed == "catalog" else translation_assets.IncompatibleTranslations):
        install(bench, bundle)
    assert not (bench / "sites/assets").exists()


def test_changed_catalog_is_replaced(catalogs):
    bench, bundle, install = catalogs
    install(bench, bundle)
    target = bench / "sites/assets/locale/hi/LC_MESSAGES/frappe.mo"
    target.write_text("previous version")
    install(bench, bundle)
    assert target.read_text() == "compiled"


def test_unrelated_local_locale_does_not_block_update(catalogs):
    bench, bundle, install = catalogs
    old = bench / "sites/assets/locale/de/LC_MESSAGES/frappe.mo"
    old.parent.mkdir(parents=True)
    old.write_text("local")
    install(bench, bundle)
    assert (bench / "sites/assets/locale/hi/LC_MESSAGES/frappe.mo").is_file()
    assert old.read_text() == "local"
