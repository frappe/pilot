from __future__ import annotations

from pathlib import Path

import pytest

from pilot.config import AppConfig
from pilot.core.app import App
from pilot.core.app.processes import AppProcessError
from tests.pilot.commands.test_commands import make_bench

_SECTION = "[tool.pilot.processes.stalwart]\n"


def _app(tmp_path: Path, pyproject: str, process_manager: str = "systemd") -> App:
    bench = make_bench(tmp_path)
    bench.config.production.process_manager = process_manager
    bench.config.production.sandbox = process_manager == "systemd"
    bench.create_directories()
    (bench.apps_path / "mail" / ".git").mkdir(parents=True)
    (bench.apps_path / "mail" / "pyproject.toml").write_text(pyproject)
    return App(AppConfig(name="mail", repo="https://github.com/frappe/mail", branch="main"), bench)


def test_reads_full_declaration(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        _SECTION + 'command = ["./stalwart", "--config", "config.toml"]\n'
        'pre_run = ["scripts/install.sh"]\n'
        'post_run = ["rm", "-f", "stalwart.sock"]\n'
        'working_dir = "/opt/stalwart"\n'
        "restart_on_failure = false\n"
        "stop_timeout = 30\n"
        'env = { STALWART_PATH = "/opt/stalwart", PORT = 8080 }\n',
    )

    (definition,) = app.processes.get_definitions()

    assert definition.name == "mail-stalwart"
    assert definition.argv == ["/opt/stalwart/stalwart", "--config", "config.toml"]
    assert definition.pre_run == ["/opt/stalwart/scripts/install.sh"]
    assert definition.post_run == ["rm", "-f", "stalwart.sock"]
    assert definition.working_dir == Path("/opt/stalwart")
    assert definition.restart_on_failure is False
    assert definition.stop_timeout == 30
    assert definition.env["STALWART_PATH"] == "/opt/stalwart"
    assert definition.env["PORT"] == "8080"
    assert definition.log_file == app.bench.logs_path / "mail-stalwart.log"
    assert definition.critical is False


def test_minimal_declaration_runs_in_the_app_directory(tmp_path: Path) -> None:
    app = _app(tmp_path, _SECTION + 'command = ["./stalwart"]\n')

    (definition,) = app.processes.get_definitions()

    assert definition.working_dir == app.path
    assert definition.argv == [str(app.path / "stalwart")]
    assert definition.restart_on_failure is True
    assert definition.pre_run == definition.post_run == []


def test_every_process_runs_with_the_bench_venv_first_on_path(tmp_path: Path) -> None:
    app = _app(tmp_path, _SECTION + 'command = ["flow", "serve"]\nenv = { VIRTUAL_ENV = "/custom" }\n')

    (definition,) = app.processes.get_definitions()

    assert definition.env["PATH"].startswith(f"{app.bench.env_path / 'bin'}:")
    assert definition.env["FRAPPE_BENCH_ROOT"] == str(app.bench.path)
    assert definition.env["PYTHONUNBUFFERED"] == "1"
    assert definition.env["VIRTUAL_ENV"] == "/custom"  # the app's own env wins


def test_frappe_command_runs_through_the_bench_helper_in_sites(tmp_path: Path) -> None:
    app = _app(tmp_path, _SECTION + 'frappe_command = ["flow-server", "serve"]\nenv = { MODE = "test" }\n')

    (definition,) = app.processes.get_definitions()

    assert definition.argv == [
        str(app.bench.python),
        "-m",
        "frappe.utils.bench_helper",
        "frappe",
        "flow-server",
        "serve",
    ]
    assert definition.working_dir == app.bench.sites_path
    assert definition.env["MODE"] == "test"


@pytest.mark.parametrize("pyproject", ["", "[project]\nname = 'mail'\n"])
def test_app_without_declarations_has_no_processes(tmp_path: Path, pyproject: str) -> None:
    assert _app(tmp_path, pyproject).processes.get_definitions() == []


@pytest.mark.parametrize(
    "pyproject",
    [
        "[tool.pilot\n",
        "[tool.pilot]\nprocesses = 1\n",
        '[tool.pilot.processes."Bad Name"]\ncommand = ["/bin/true"]\n',
        # `mail` + `smtp-relay` would share a name with app `mail-smtp` + `relay`.
        '[tool.pilot.processes.smtp-relay]\ncommand = ["/bin/true"]\n',
        _SECTION + "restart_on_failure = true\n",
        _SECTION + "command = []\n",
        _SECTION + 'command = "/bin/true"\n',
        _SECTION + 'command = ["/bin/true\\n[Service]"]\n',
        _SECTION + 'command = ["/bin/true"]\npre_run = "echo hi"\n',
        _SECTION + 'command = ["/bin/true"]\nenv = { "bad-key" = "v" }\n',
        _SECTION + 'command = ["/bin/true"]\nenv = { DEBUG = true }\n',
        _SECTION + 'command = ["/bin/true"]\nrestart_on_failure = "yes"\n',
        _SECTION + 'command = ["/bin/true"]\nstop_timeout = true\n',
        _SECTION + 'command = ["/bin/true"]\nfrappe_command = ["flow-server", "serve"]\n',
        _SECTION + 'frappe_command = ["flow-server", "serve"]\nworking_dir = "server"\n',
        _SECTION + 'command = ["/bin/true"]\nsocket = "/tmp/app.sock"\n',
        _SECTION + 'command = ["/bin/true"]\nsocket = "../app.sock"\n',
        _SECTION + 'command = ["/bin/true"]\nsocket = ""\n',
    ],
)
def test_malformed_declaration_is_rejected(tmp_path: Path, pyproject: str) -> None:
    with pytest.raises(AppProcessError, match="App 'mail'"):
        _app(tmp_path, pyproject).processes.get_definitions()


def test_a_socket_does_not_take_the_place_of_a_file_or_leave_through_a_link(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    for socket in ("bench.toml", "linked/app.sock"):
        app = _app(
            tmp_path / socket.replace("/", "-"), _SECTION + f'command = ["/bin/true"]\nsocket = "{socket}"\n'
        )
        (app.bench.path / "bench.toml").touch()
        (app.bench.path / "linked").symlink_to(outside)

        with pytest.raises(AppProcessError, match="is a file or leaves the bench folder"):
            app.processes.get_definitions()


def test_a_process_declares_sandbox_paths(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        _SECTION
        + 'command = ["./stalwart"]\nread_paths = ["/opt/models"]\nwrite_paths = ["/var/lib/stalwart"]\n',
    )

    (definition,) = app.processes.get_definitions()

    assert definition.read_paths == ["/opt/models"]
    assert definition.write_paths == ["/var/lib/stalwart"]


def test_a_process_cannot_ask_for_ssh_keys(tmp_path: Path) -> None:
    app = _app(tmp_path, _SECTION + 'command = ["./stalwart"]\nread_paths = ["~/.ssh"]\n')

    with pytest.raises(AppProcessError, match="must be a directory below one of"):
        app.processes.get_definitions()


def test_a_bench_without_the_sandbox_ignores_process_sandbox_paths(tmp_path: Path) -> None:
    app = _app(tmp_path, _SECTION + 'command = ["./stalwart"]\nread_paths = ["~/.ssh"]\n', "supervisor")

    (definition,) = app.processes.get_definitions()

    assert definition.read_paths == definition.write_paths == []


def test_the_app_sandbox_table_is_read_through_the_app(tmp_path: Path) -> None:
    app = _app(tmp_path, '[tool.pilot.sandbox]\nwrite_paths = ["/var/cache/mail"]\n')

    assert app.processes.get_sandbox_paths().write == ("/var/cache/mail",)

    bad = _app(tmp_path / "bad", '[tool.pilot.sandbox]\nread_paths = ["../outside"]\n')
    with pytest.raises(AppProcessError, match="App 'mail'"):
        bad.processes.get_sandbox_paths()


def test_an_app_declares_a_folder_in_its_bench(tmp_path: Path) -> None:
    app = _app(tmp_path, '[tool.pilot.sandbox]\nwrite_paths = ["flow-server"]\n')

    assert app.processes.get_sandbox_paths().write == (str(app.bench.path.resolve() / "flow-server"),)


def test_a_process_declares_a_folder_in_its_bench(tmp_path: Path) -> None:
    app = _app(tmp_path, _SECTION + 'command = ["./stalwart"]\nwrite_paths = ["stalwart-data"]\n')

    (definition,) = app.processes.get_definitions()

    assert definition.write_paths == [str(app.bench.path.resolve() / "stalwart-data")]


def test_a_process_with_a_socket_starts_on_its_first_connection(tmp_path: Path) -> None:
    app = _app(
        tmp_path, _SECTION + 'frappe_command = ["flow-server", "serve"]\nsocket = "flow-server/flow.sock"\n'
    )

    (definition,) = app.processes.get_definitions()

    assert definition.listen_address == str(app.bench.path / "flow-server" / "flow.sock")
    assert definition.starts_on_connect is True
