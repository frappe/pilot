from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).parents[2] / "install.sh"
INSTALLER_FUNCTIONS = INSTALLER.read_text().split(
    "# ── run ───────────────────────────────────────────────────────────────────────"
)[0]

EXPECTED_PACKAGES = {
    "macos": [
        "mariadb@11.8",
        "postgresql@16",
        "redis",
        "nginx",
        "certbot",
    ],
    "debian": [
        "mariadb-server",
        "mariadb-client",
        "libmariadb-dev",
        "postgresql",
        "postgresql-client",
        "libpq-dev",
        "pkg-config",
        "redis-server",
        "nginx",
        "certbot",
        "supervisor",
        "libnginx-mod-http-modsecurity",
    ],
    "ubuntu": [
        "mariadb-server",
        "mariadb-client",
        "libmariadb-dev",
        "postgresql",
        "postgresql-client",
        "libpq-dev",
        "pkg-config",
        "redis-server",
        "nginx",
        "certbot",
        "supervisor",
        "libnginx-mod-http-modsecurity",
    ],
    "fedora": [
        "mariadb-server",
        "mariadb",
        "mariadb-connector-c-devel",
        "postgresql-server",
        "postgresql",
        "libpq-devel",
        "pkgconf-pkg-config",
        "valkey",
        "nginx",
        "certbot",
        "supervisor",
        "nginx-mod-modsecurity",
    ],
    "arch": [
        "mariadb",
        "mariadb-clients",
        "mariadb-libs",
        "postgresql",
        "postgresql-libs",
        "pkgconf",
        "redis",
        "nginx",
        "certbot",
        "supervisor",
    ],
}


def run_installer_functions(body: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for executable in ("node", "sudo"):
        path = bin_dir / executable
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return subprocess.run(
        ["sh", "-c", f"{INSTALLER_FUNCTIONS}\n{body}"],
        capture_output=True,
        check=False,
        env=env,
        text=True,
    )


@pytest.mark.parametrize(("distro", "expected"), EXPECTED_PACKAGES.items())
def test_system_packages_present_checks_distro_packages(
    distro: str, expected: list[str], tmp_path: Path
) -> None:
    result = run_installer_functions(
        f"""
DISTRO={distro}
base_tools_present() {{ return 0; }}
pkg_available() {{ return 0; }}
pkg_installed() {{ printf '%s\\n' "$1"; return 0; }}
system_packages_present
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected


@pytest.mark.parametrize("distro", EXPECTED_PACKAGES)
def test_system_packages_present_fails_when_required_package_is_missing(distro: str, tmp_path: Path) -> None:
    missing = EXPECTED_PACKAGES[distro][0]
    result = run_installer_functions(
        f"""
DISTRO={distro}
base_tools_present() {{ return 0; }}
pkg_available() {{ return 1; }}
pkg_installed() {{ [ "$1" != "{missing}" ]; }}
system_packages_present
""",
        tmp_path,
    )

    assert result.returncode != 0


@pytest.mark.parametrize("distro", EXPECTED_PACKAGES)
@pytest.mark.parametrize("database_installed", [False, True])
def test_system_packages_are_installed_in_one_transaction(
    distro: str, database_installed: bool, tmp_path: Path
) -> None:
    installed_package = EXPECTED_PACKAGES[distro][0] if database_installed else ""
    result = run_installer_functions(
        f"""
DISTRO={distro}
is_root() {{ return 0; }}
services_to_disable() {{ :; }}
ensure_curl() {{ :; }}
add_distro_repos() {{ :; }}
pkg_update() {{ :; }}
pkg_available() {{ return 0; }}
pkg_installed() {{ [ "$1" = "{installed_package}" ]; }}
pkg_install() {{ printf 'install:%s\\n' "$*"; }}
enable_cron() {{ :; }}
disable_system_services() {{ :; }}
install_node() {{ :; }}
ensure_tzdata() {{ :; }}
install_system_packages
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    installs = [line for line in result.stdout.splitlines() if line.startswith("install:")]
    assert len(installs) == 1
    packages = installs[0].removeprefix("install:").split()
    expected = {"git", *EXPECTED_PACKAGES[distro]} - {installed_package}
    assert expected <= set(packages)
    if database_installed:
        assert installed_package not in packages


def test_non_root_install_skips_provisioning_only_when_stack_is_present(
    tmp_path: Path,
) -> None:
    skipped = run_installer_functions(
        """
DISTRO=ubuntu
is_root() { return 1; }
system_packages_present() { return 0; }
ensure_curl() { echo ensure_curl; }
node() { echo v24.0.0; }
install_system_packages
""",
        tmp_path,
    )
    assert skipped.returncode == 0, skipped.stderr
    assert skipped.stdout == ""

    provisioned = run_installer_functions(
        """
DISTRO=ubuntu
is_root() { return 1; }
system_packages_present() { return 1; }
ensure_curl() { echo ensure_curl; }
add_distro_repos() { echo add_distro_repos; }
pkg_update() { echo pkg_update; }
bootstrap_packages() { echo bootstrap-package; }
enable_cron() { echo enable_cron; }
database_packages() { echo database-package; }
production_packages() { echo production-package; }
pkg_install() { echo "pkg_install $*"; }
disable_system_services() { echo disable_system_services; }
install_node() { echo install_node; }
ensure_tzdata() { echo ensure_tzdata; }
install_system_packages
""",
        tmp_path,
    )
    assert provisioned.returncode == 0, provisioned.stderr
    assert (
        "pkg_install bootstrap-package database-package production-package" in provisioned.stdout.splitlines()
    )


def test_non_root_install_rejects_old_node_without_provisioning(tmp_path: Path) -> None:
    """An old `node` first on PATH must fail here, not later during bench setup."""
    result = run_installer_functions(
        """
DISTRO=ubuntu
is_root() { return 1; }
system_packages_present() { return 0; }
ensure_curl() { echo ensure_curl; }
node() { echo v22.14.0; }
install_system_packages
""",
        tmp_path,
    )
    assert result.returncode == 1
    assert "ensure_curl" not in result.stdout
    assert "found v22.14.0 at" in result.stdout


def zoneinfo_dir(tmp_path: Path, *, with_alias: bool) -> Path:
    directory = tmp_path / "zoneinfo" / "Asia"
    directory.mkdir(parents=True, exist_ok=True)
    if with_alias:
        (directory / "Calcutta").write_text("")
    return directory.parent


@pytest.mark.parametrize("distro", ["ubuntu", "debian"])
def test_missing_timezone_aliases_are_installed(distro: str, tmp_path: Path) -> None:
    result = run_installer_functions(
        f"""
DISTRO={distro}
ZONEINFO_DIR={zoneinfo_dir(tmp_path, with_alias=False)}
pkg_install() {{ echo "pkg_install $*"; }}
ensure_tzdata_legacy
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert "pkg_install tzdata-legacy" in result.stdout


def test_present_timezone_aliases_install_nothing(tmp_path: Path) -> None:
    result = run_installer_functions(
        f"""
DISTRO=ubuntu
ZONEINFO_DIR={zoneinfo_dir(tmp_path, with_alias=True)}
pkg_install() {{ echo "pkg_install $*"; }}
ensure_tzdata_legacy
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("distro", ["fedora", "arch"])
def test_distros_shipping_aliases_in_tzdata_install_nothing(distro: str, tmp_path: Path) -> None:
    result = run_installer_functions(
        f"""
DISTRO={distro}
ZONEINFO_DIR={zoneinfo_dir(tmp_path, with_alias=False)}
pkg_install() {{ echo "pkg_install $*"; }}
ensure_tzdata_legacy
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_unavailable_timezone_alias_package_does_not_abort_the_install(tmp_path: Path) -> None:
    result = run_installer_functions(
        f"""
set -e
DISTRO=ubuntu
ZONEINFO_DIR={zoneinfo_dir(tmp_path, with_alias=False)}
pkg_install() {{ return 1; }}
ensure_tzdata_legacy
echo reached_the_end
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert "Warning: tzdata-legacy is unavailable" in result.stdout
    assert "reached_the_end" in result.stdout


def test_user_pass_never_installs_timezone_data(tmp_path: Path) -> None:
    """The bench user may have no sudo; the root pass installs tzdata."""
    result = run_installer_functions(
        """
require_linger() { :; }
fetch_pilot() { :; }
ensure_uv() { :; }
add_pilot_to_path() { :; }
ensure_admin_venv() { :; }
chmod() { :; }
PILOT_DIR=/nonexistent
pkg_install() { echo "pkg_install $*"; }
install_for_user
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert "pkg_install" not in result.stdout


def test_missing_waf_module_is_skipped_with_a_warning(tmp_path: Path) -> None:
    """Ubuntu 22.04 does not package the ModSecurity module."""
    result = run_installer_functions(
        """
DISTRO=ubuntu
pkg_available() { return 1; }
production_packages
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert "WAF is unavailable" in result.stderr
    assert result.stdout.splitlines() == ["nginx", "certbot", "supervisor"]


def test_arch_keeps_an_installed_mariadb_provider(tmp_path: Path) -> None:
    """mariadb-lts provides mariadb; installing mariadb would conflict."""
    result = run_installer_functions(
        """
DISTRO=arch
pkg_installed() { case "$1" in mariadb*) return 0 ;; *) return 1 ;; esac; }
database_packages
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["postgresql", "postgresql-libs", "pkgconf", "redis"]


# --ci drops the database servers (init installs what the bench manages),
# production traffic serving, and headless browsers. Ubuntu is pinned exactly
# since that is what CI runs; the other distros only pin what must be absent.
CI_UBUNTU_PACKAGES = [
    "git",
    "curl",
    "bash",
    "sudo",
    "ca-certificates",
    "python3",
    "python3-dev",
    "build-essential",
    "tzdata",
    "cron",
    "file",
    "ripgrep",
    "mariadb-client",
    "libmariadb-dev",
    "postgresql-client",
    "libpq-dev",
    "pkg-config",
    "redis-server",
]

# Server, production, and browser packages per distro. Fedora's *client* is
# literally named mariadb, so this cannot be one shared list.
CI_DROPPED_PACKAGES = {
    "macos": ["mariadb@11.8", "postgresql@16", "nginx", "certbot"],
    "debian": [
        "mariadb-server",
        "postgresql",
        "nginx",
        "certbot",
        "supervisor",
        "libnginx-mod-http-modsecurity",
        "libnss3",
    ],
    "ubuntu": [
        "mariadb-server",
        "postgresql",
        "nginx",
        "certbot",
        "supervisor",
        "libnginx-mod-http-modsecurity",
        "libnss3",
    ],
    "fedora": [
        "mariadb-server",
        "postgresql-server",
        "nginx",
        "certbot",
        "supervisor",
        "nginx-mod-modsecurity",
        "nss",
    ],
    "arch": ["mariadb", "postgresql", "nginx", "certbot", "supervisor", "nss"],
}


def _install_packages(distro: str, tmp_path: Path, mode: str = "CI_MODE") -> list[str]:
    result = run_installer_functions(
        f"""
DISTRO={distro}
{mode}=1
add_distro_repos() {{ :; }}
is_root() {{ return 0; }}
services_to_disable() {{ :; }}
ensure_curl() {{ :; }}
pkg_update() {{ :; }}
pkg_available() {{ return 1; }}
pkg_installed() {{ return 1; }}
pkg_install() {{ printf 'install:%s\\n' "$*"; }}
enable_cron() {{ :; }}
disable_system_services() {{ :; }}
install_node() {{ :; }}
ensure_tzdata() {{ :; }}
install_system_packages
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    installs = [line for line in result.stdout.splitlines() if line.startswith("install:")]
    assert len(installs) == 1
    return installs[0].removeprefix("install:").split()


def test_ci_mode_installs_the_full_client_stack(tmp_path: Path) -> None:
    assert _install_packages("ubuntu", tmp_path) == CI_UBUNTU_PACKAGES


@pytest.mark.parametrize("distro", EXPECTED_PACKAGES)
def test_ci_mode_drops_servers_and_production(distro: str, tmp_path: Path) -> None:
    installed = _install_packages(distro, tmp_path)
    assert "git" in installed
    assert not (set(CI_DROPPED_PACKAGES[distro]) & set(installed))


# An app host with a separate database VM drops only the database servers.
# Fedora's and Arch's *client* packages are literally named mariadb and postgresql.
DATABASE_SERVER_PACKAGES = {
    "debian": ["mariadb-server", "postgresql"],
    "ubuntu": ["mariadb-server", "postgresql"],
    "fedora": ["mariadb-server", "postgresql-server"],
    "arch": ["mariadb", "postgresql"],
}


@pytest.mark.parametrize("distro", DATABASE_SERVER_PACKAGES)
def test_no_database_server_drops_only_the_database_servers(distro: str, tmp_path: Path) -> None:
    result = run_installer_functions(
        f"""
DISTRO={distro}
NO_DATABASE_SERVER=1
base_tools_present() {{ return 0; }}
pkg_available() {{ return 0; }}
pkg_installed() {{ printf '%s\\n' "$1"; return 0; }}
system_packages_present
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    servers = DATABASE_SERVER_PACKAGES[distro]
    assert result.stdout.splitlines() == [p for p in EXPECTED_PACKAGES[distro] if p not in servers]

    installed = _install_packages(distro, tmp_path, mode="NO_DATABASE_SERVER")
    assert not set(servers) & set(installed)
    # pkg_available fails in the install helper, so no WAF module is expected.
    expected = (
        set(EXPECTED_PACKAGES[distro])
        - set(servers)
        - {"libnginx-mod-http-modsecurity", "nginx-mod-modsecurity"}
    )
    assert expected <= set(installed)


@pytest.mark.parametrize(("distro", "is_added"), [("debian", True), ("ubuntu", True), ("fedora", False)])
def test_no_database_server_still_adds_the_mariadb_repository(
    distro: str, is_added: bool, tmp_path: Path
) -> None:
    """The client and mariadb-dump must match the 11.8 server on the database VM."""
    result = run_installer_functions(
        f"""
DISTRO={distro}
NO_DATABASE_SERVER=1
fetch_and_run_as_root() {{ echo "fetch $*"; }}
add_distro_repos
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert ("--mariadb-server-version=mariadb-11.8" in result.stdout) is is_added


def test_no_database_server_skips_the_mariadbd_apparmor_override(tmp_path: Path) -> None:
    apparmor = tmp_path / "apparmor.d"
    apparmor.mkdir()
    (apparmor / "mariadbd").write_text("profile mariadbd /usr/sbin/mariadbd {\n}\n")
    result = run_installer_functions(
        f"""
NO_DATABASE_SERVER=1
bench_home() {{ echo /home/frappe; }}
APPARMOR_DIR={apparmor}
install_mariadb_apparmor_override frappe
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert not (apparmor / "local").exists()


def test_no_database_server_is_accepted_on_the_command_line(tmp_path: Path) -> None:
    result = subprocess.run(
        ["sh", "-c", f'{INSTALLER_FUNCTIONS}\necho "mode=$NO_DATABASE_SERVER"', "sh", "--no-database-server"],
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "mode=1" in result.stdout


def test_sudoers_grant_falls_back_when_wildcards_are_rejected(tmp_path: Path) -> None:
    """sudo-rs on Ubuntu 26.04 rejects wildcards in arguments."""
    result = run_installer_functions(
        """
is_root() { return 0; }
visudo() { ! grep -q '\\*' "$2"; }
sudo() { echo "sudo-rs 0.2.13"; }
install() { cp "$3" "$TARGET"; }
TARGET=$(mktemp)
write_sudoers_file frappe-pilot-certbot "frappe ALL=(ALL) NOPASSWD: /usr/bin/test -f /a/*/b" "frappe ALL=(ALL) NOPASSWD: /usr/bin/test"
cat "$TARGET"
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "frappe ALL=(ALL) NOPASSWD: /usr/bin/test"
    assert "without argument limits" in result.stderr


def test_a_rerun_leaves_enabled_services_running(tmp_path: Path) -> None:
    """Production setup enables nginx; a root rerun must not take every bench down."""
    result = run_installer_functions(
        """
systemctl() { [ "$1" = "is-enabled" ] && [ "$2" = "nginx" ]; }
services_to_disable
""",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert "nginx" not in result.stdout.split()
    assert "mariadb" in result.stdout.split()


@pytest.mark.parametrize(
    ("version", "is_accepted"), [("v18.20.3", False), ("v24.1.0", True), ("v26.0.0", True)]
)
def test_node_24_or_later_is_accepted(version: str, is_accepted: bool, tmp_path: Path) -> None:
    """Frappe needs Node 24 or later, and Arch and Homebrew install the current release."""
    result = run_installer_functions(
        f"""
DISTRO=ubuntu
node() {{ echo "{version}"; }}
install_node
echo reached_the_end
""",
        tmp_path,
    )
    assert ("reached_the_end" in result.stdout) is is_accepted
    assert ("Node.js 24 or later" in result.stdout) is not is_accepted


@pytest.mark.parametrize(
    ("os_release", "supported"),
    [
        ('ID=ubuntu\nVERSION_ID="22.04"\n', False),
        ('ID=ubuntu\nVERSION_ID="24.04"\n', True),
        ('ID=debian\nVERSION_ID="11"\n', False),
        ('ID=debian\nVERSION_ID="13"\n', True),
        ("ID=debian\n", True),  # testing and sid carry no VERSION_ID
        ('ID=fedora\nVERSION_ID="42"\n', False),
        ('ID=fedora\nVERSION_ID="44"\n', True),
        ('ID=linuxmint\nID_LIKE=ubuntu\nVERSION_ID="21.3"\n', True),
    ],
)
def test_only_the_last_two_releases_are_supported(os_release: str, supported: bool, tmp_path: Path) -> None:
    release_file = tmp_path / "os-release"
    release_file.write_text(os_release)

    result = run_installer_functions(f"require_supported_release {release_file}", tmp_path)

    assert (result.returncode == 0) is supported


@pytest.mark.parametrize("user_exists", [False, True])
def test_a_created_bench_user_gets_the_user_bus_in_bashrc(user_exists: bool, tmp_path: Path) -> None:
    """`systemctl --user` needs both variables in a shell opened with `su` or `sudo -iu`."""
    home = tmp_path / "home"
    home.mkdir()
    result = run_installer_functions(
        f"""
id() {{ {"return 0" if user_exists else "return 1"}; }}
useradd() {{ :; }}
usermod() {{ :; }}
chown() {{ :; }}
getent() {{ echo "frappe:x:1001:1001::{home}:/bin/bash"; }}
create_bench_user frappe
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    bashrc = home / ".bashrc"
    if user_exists:
        assert not bashrc.exists()
    else:
        assert bashrc.read_text() == (
            'export XDG_RUNTIME_DIR="/run/user/$(id -u)"\n'
            'export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"\n'
        )


FEED = """<feed xmlns="http://www.w3.org/2005/Atom">
  <link type="text/html" rel="alternate" href="https://github.com/frappe/pilot/releases"/>
  <entry><link rel="alternate" type="text/html" href="https://github.com/frappe/pilot/releases/tag/v0.0.103-pre-alpha"/></entry>
  <entry><link rel="alternate" type="text/html" href="https://github.com/frappe/pilot/releases/tag/v0.0.102-pre-alpha"/></entry>
</feed>"""


@pytest.mark.parametrize(
    ("version", "tag"),
    [("", "v0.0.103-pre-alpha"), ("v0.0.87", "v0.0.87")],
)
def test_the_release_asset_comes_from_the_feed_or_the_pinned_version(
    version: str, tag: str, tmp_path: Path
) -> None:
    feed = tmp_path / "releases.atom"
    feed.write_text(FEED)
    result = run_installer_functions(
        f'curl() {{ echo "$*" >> {tmp_path}/curl.log; cat {feed}; }}\nPILOT_VERSION="{version}"\nrelease_asset_url',
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"https://github.com/frappe/pilot/releases/download/{tag}/pilot.tar.gz"
    calls = (tmp_path / "curl.log").read_text() if (tmp_path / "curl.log").exists() else ""
    assert ("https://github.com/frappe/pilot/releases.atom" in calls) is not bool(version)


def test_an_unreadable_feed_finds_no_release(tmp_path: Path) -> None:
    result = run_installer_functions('curl() { return 22; }\nPILOT_VERSION=""\nrelease_asset_url', tmp_path)

    assert result.returncode != 0
    assert result.stdout == ""


_FAKE_SUDO = """
is_root() { return 1; }
sudo() {
    [ "$1" = "-n" ] && return 0
    [ "$1" = "--version" ] && { echo "sudo 1.9"; return 0; }
    echo "sudo $*" >> "$LOG"
    case "$1" in
        visudo) return 0 ;;
        install) cp "$4" "$5" ;;
    esac
}
"""


def test_a_non_root_install_adds_the_build_swap_helper_through_sudo(tmp_path: Path) -> None:
    result = run_installer_functions(
        _FAKE_SUDO
        + f"""
LOG={tmp_path}/sudo.log
uname() {{ echo Linux; }}
command() {{ return 0; }}
BUILD_SWAP_HELPER={tmp_path}/pilot-build-swap
ensure_build_swap_helper
cat "$LOG"
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert "sudo install -m 755" in result.stdout
    assert "sudo visudo -cf" in result.stdout
    assert "-pilot-build-swap" in result.stdout.splitlines()[-1]
    assert "pilot-build-swap on|off" in (tmp_path / "pilot-build-swap").read_text()


def test_an_installed_build_swap_helper_needs_no_sudo(tmp_path: Path) -> None:
    helper = tmp_path / "pilot-build-swap"
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    result = run_installer_functions(
        _FAKE_SUDO
        + f"""
LOG={tmp_path}/sudo.log
BUILD_SWAP_HELPER={helper}
ensure_build_swap_helper
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "sudo.log").exists()


def test_a_non_root_install_without_working_sudo_only_warns(tmp_path: Path) -> None:
    result = run_installer_functions(
        f"""
is_root() {{ return 1; }}
sudo() {{ return 1; }}
SUDO_PASS=wrong
uname() {{ echo Linux; }}
command() {{ return 0; }}
BUILD_SWAP_HELPER={tmp_path}/pilot-build-swap
ensure_build_swap_helper
echo continued
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert "could not install the build swap helper" in result.stderr
    assert result.stdout.strip().endswith("continued")
    assert not (tmp_path / "pilot-build-swap").exists()


@pytest.mark.parametrize(
    ("profile", "is_overridden"),
    [
        ("profile mariadbd /usr/sbin/mariadbd {\n  include if exists <local/mariadbd>\n}\n", True),
        # MariaDB's own repo ships the profile as comments only, so it confines nothing.
        ("# This file is intentionally empty to disable apparmor by default\n", False),
        (None, False),
    ],
)
def test_distro_mariadbd_profile_gets_pilot_s_directories(
    profile: str | None, is_overridden: bool, tmp_path: Path
) -> None:
    """Ubuntu 26.04's enforced mariadbd profile blocks Pilot's my.cnf under ~/pilot (#844)."""
    apparmor = tmp_path / "apparmor.d"
    apparmor.mkdir()
    if profile is not None:
        (apparmor / "mariadbd").write_text(profile)
    result = run_installer_functions(
        f"""
bench_home() {{ echo /home/frappe; }}
apparmor_parser() {{ echo "reloaded $*"; }}
APPARMOR_DIR={apparmor}
install_mariadb_apparmor_override frappe
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    override = apparmor / "local" / "mariadbd"
    assert override.exists() is is_overridden
    if is_overridden:
        assert "owner /home/frappe/pilot/databases/mariadb/** rwk," in override.read_text()
        # Without it the unit never reports ready and its start times out.
        assert "owner /run/user/*/systemd/notify w," in override.read_text()
        assert f"reloaded -r {apparmor}/mariadbd" in result.stdout


def test_mariadbd_override_keeps_admin_rules_and_other_bench_users(tmp_path: Path) -> None:
    """A rerun replaces only this user's block; rules an admin or another bench user added stay."""
    apparmor = tmp_path / "apparmor.d"
    (apparmor / "local").mkdir(parents=True)
    (apparmor / "mariadbd").write_text("profile mariadbd /usr/sbin/mariadbd {\n}\n")
    (apparmor / "local" / "mariadbd").write_text("/srv/mysql/** rwk,\n")
    result = run_installer_functions(
        f"""
bench_home() {{ echo "/home/$1"; }}
apparmor_parser() {{ :; }}
APPARMOR_DIR={apparmor}
install_mariadb_apparmor_override frappe
install_mariadb_apparmor_override erp
install_mariadb_apparmor_override frappe
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    override = (apparmor / "local" / "mariadbd").read_text()
    assert override.startswith("/srv/mysql/** rwk,\n")
    assert override.count("# BEGIN Pilot for 'frappe'") == 1
    assert override.count("owner /home/frappe/pilot/databases/mariadb/** rwk,") == 1
    assert "owner /home/erp/pilot/databases/mariadb/** rwk," in override


@pytest.mark.parametrize(
    ("restricted", "has_executor", "is_installed"),
    [("1", True, True), ("0", True, False), ("1", False, False)],
)
def test_systemd_executor_may_create_sandbox_namespaces_where_ubuntu_blocks_them(
    restricted: str, has_executor: bool, is_installed: bool, tmp_path: Path
) -> None:
    """Without it the sandbox trial fails with exit 226 on Ubuntu 24.04+, and benches run unsandboxed."""
    apparmor = tmp_path / "apparmor.d"
    apparmor.mkdir()
    sysctl = tmp_path / "restrict"
    sysctl.write_text(f"{restricted}\n")
    executor = tmp_path / "systemd-executor"
    if has_executor:
        executor.write_text("")
        executor.chmod(0o755)
    result = run_installer_functions(
        f"""
apparmor_parser() {{ echo "reloaded $*"; }}
APPARMOR_DIR={apparmor} SYSTEMD_EXECUTOR={executor} USERNS_RESTRICT_SYSCTL={sysctl}
install_systemd_executor_userns_profile
""",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    profile = apparmor / "pilot-systemd-executor"
    assert profile.exists() is is_installed
    if is_installed:
        assert f"profile pilot-systemd-executor {executor} flags=(unconfined) {{" in profile.read_text()
        assert "  userns," in profile.read_text()
        assert f"reloaded -r {profile}" in result.stdout
