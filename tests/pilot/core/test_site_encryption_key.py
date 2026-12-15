import json
import sys
import sysconfig

import pytest
from cryptography.fernet import Fernet

from pilot.config import BenchConfig
from pilot.core.bench import Bench
from pilot.core.site.commands import SiteCommands
from pilot.exceptions import CommandError

FAKE_FRAPPE = """
import json
from pathlib import Path

class _Dict(dict):
    __getattr__ = dict.get

conf = _Dict()
state = {}

def init(site, sites_path):
    state["site"] = site

def connect():
    conf.update(json.loads(Path(state["site"], "site_config.json").read_text()))
    state["rows"] = [_Dict(row) for row in json.loads(Path("auth.json").read_text())]

class DB:
    def sql(self, query, values=None, as_dict=False):
        if query.startswith("select"):
            return [row for row in state["rows"] if row["encrypted"] == 1]
        password, *key = values
        for row in state["rows"]:
            if [row["doctype"], row["name"], row["fieldname"]] == key:
                row["password"] = password

    def commit(self):
        if Path("fail-commit").exists():
            raise RuntimeError("commit failed")
        Path("auth.json").write_text(json.dumps(state["rows"]))

db = DB()

def destroy():
    pass
"""

FAKE_INSTALLER = """
import json
from pathlib import Path
import frappe

def update_site_config(key, value):
    path = Path(frappe.state["site"], "site_config.json")
    config = json.loads(path.read_text())
    config[key] = value
    path.write_text(json.dumps(config))
"""


@pytest.fixture(autouse=True)
def bench_python_packages(monkeypatch) -> None:
    """The bench Python runs outside this venv; give it the venv's packages."""
    monkeypatch.setenv("PYTHONPATH", sysconfig.get_path("purelib"))


def _site(tmp_path, old_key: str):
    root = tmp_path / "benches/dev"
    root.mkdir(parents=True)
    BenchConfig.default("dev", benches_root=root.parent).write(root)
    bench = Bench(root)
    bench.create_directories()
    bench.python.parent.mkdir(parents=True)
    bench.python.symlink_to(sys.executable)
    (bench.sites_path / "frappe").mkdir()
    (bench.sites_path / "frappe/__init__.py").write_text(FAKE_FRAPPE)
    (bench.sites_path / "frappe/installer.py").write_text(FAKE_INSTALLER)
    site = bench.site("site.local")
    site.path.mkdir(parents=True)
    (site.path / "site_config.json").write_text(json.dumps({"encryption_key": old_key}))
    rows = [
        {"doctype": "Email Account", "name": "Support", "fieldname": "password", "encrypted": 1},
        {"doctype": "User", "name": "Administrator", "fieldname": "password", "encrypted": 0},
    ]
    rows[0]["password"] = Fernet(old_key.encode()).encrypt(b"mail-secret").decode()
    rows[1]["password"] = "$pbkdf2-hash"
    (bench.sites_path / "auth.json").write_text(json.dumps(rows))
    return bench, site


def test_rotating_re_encrypts_stored_secrets_with_the_new_key(tmp_path) -> None:
    old_key = Fernet.generate_key().decode()
    bench, site = _site(tmp_path, old_key)

    SiteCommands(site).rotate_encryption_key()

    new_key = site.config_file.read()["encryption_key"]
    encrypted, hashed = json.loads((bench.sites_path / "auth.json").read_text())
    assert new_key != old_key
    assert Fernet(new_key.encode()).decrypt(encrypted["password"].encode()) == b"mail-secret"
    assert hashed["password"] == "$pbkdf2-hash"


def test_a_failed_commit_puts_the_old_key_back(tmp_path) -> None:
    old_key = Fernet.generate_key().decode()
    bench, site = _site(tmp_path, old_key)
    stored = (bench.sites_path / "auth.json").read_text()
    (bench.sites_path / "fail-commit").touch()

    with pytest.raises(CommandError, match="commit failed"):
        SiteCommands(site).rotate_encryption_key()

    assert site.config_file.read()["encryption_key"] == old_key
    assert (bench.sites_path / "auth.json").read_text() == stored
