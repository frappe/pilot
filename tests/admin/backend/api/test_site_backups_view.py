"""Tests for /api/v1/sites/<name>/backups and /backup-schedule routes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import Mock, PropertyMock, patch

from pilot.config import BenchConfig


def _client(bench_root: Path, password: str = "secret"):
    from admin.backend.app import create_app
    from admin.backend.internal.session import Session
    from pilot.core.bench import Bench

    bench_root.mkdir(parents=True, exist_ok=True)
    (bench_root / "bench.toml").write_text(
        BenchConfig.from_flat(bench_root.name, {"admin_enabled": True, "admin_password": password}).dumps()
    )
    app = create_app(bench_root)
    app.config["TESTING"] = True
    client = app.test_client()
    client.set_cookie("sid", Session(Bench(bench_root)).issue_session_token()[0])
    return client


def _make_site(bench_root: Path, name: str, **config) -> None:
    site_dir = bench_root / "sites" / name
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(json.dumps(config))


def _make_backup_file(bench_root: Path, site: str, timestamp: str, suffix: str) -> Path:
    backups_dir = bench_root / "sites" / site / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    path = backups_dir / f"{timestamp}-{site}-{suffix}"
    path.write_text("data")
    return path


def _request(client, method, path, **kwargs):
    with patch(
        "pilot.internal.tasks.runner.task_workers.wake",
        return_value=False,
    ):
        return getattr(client, method)(path, **kwargs)


def test_backup_site_queues_task(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    response = _request(client, "post", "/api/v1/sites/site.localhost/backups")

    body = response.get_json()
    assert response.status_code == 202
    assert body["command"] == "backup-site"
    assert body["args"] == {"site": "site.localhost", "with_files": True}


def test_backup_site_rejects_missing_site(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)

    response = _request(client, "post", "/api/v1/sites/missing.localhost/backups")

    assert response.status_code == 404


def test_list_backups_includes_local_files(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    client = _client(bench_root)

    response = client.get("/api/v1/sites/site.localhost/backups")

    body = response.get_json()
    assert response.status_code == 200
    assert body[0]["timestamp"] == "20240101_000000"
    assert body[0]["files"][0]["kind"] == "database"


def test_list_backups_dates_local_files_by_mtime_not_filename(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    path = _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    os.utime(path, (1704048000, 1704048000))
    client = _client(bench_root)

    response = client.get("/api/v1/sites/site.localhost/backups")

    assert response.get_json()[0]["created_at"] == "2023-12-31T18:40:00+00:00"


def test_get_backup_returns_the_matching_set(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    client = _client(bench_root)

    response = client.get("/api/v1/sites/site.localhost/backups/20240101_000000")

    assert response.status_code == 200
    assert response.get_json()["timestamp"] == "20240101_000000"


def test_delete_backup_queues_task_with_the_set_files(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "site_config_backup.json")
    client = _client(bench_root)

    response = _request(client, "delete", "/api/v1/sites/site.localhost/backups/20240101_000000")

    body = response.get_json()
    assert response.status_code == 202
    assert body["command"] == "delete-backup"
    assert sorted(body["args"]["filenames"]) == [
        "20240101_000000-site.localhost-database.sql.gz",
        "20240101_000000-site.localhost-site_config_backup.json",
    ]


def test_delete_backup_404s_for_an_unknown_timestamp(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    response = _request(client, "delete", "/api/v1/sites/site.localhost/backups/20240101_000000")

    assert response.status_code == 404


def test_get_backup_404s_for_an_unknown_timestamp(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    response = client.get("/api/v1/sites/site.localhost/backups/20240101_000000")

    assert response.status_code == 404


def test_download_backup_file_serves_the_file(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    client = _client(bench_root)

    response = client.get(
        "/api/v1/sites/site.localhost/backups/20240101_000000/files/"
        "20240101_000000-site.localhost-database.sql.gz/content"
    )

    assert response.status_code == 200
    assert response.data == b"data"
    assert (response.headers["Cache-Control"], response.headers["Accept-Ranges"]) == ("no-cache", "bytes")


def test_download_backup_file_resumes_and_revalidates(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    client = _client(bench_root)
    url = (
        "/api/v1/sites/site.localhost/backups/20240101_000000/files/"
        "20240101_000000-site.localhost-database.sql.gz/content"
    )

    resumed = client.get(url, headers={"Range": "bytes=2-"})
    unchanged = client.get(url, headers={"If-None-Match": client.get(url).headers["ETag"]})

    assert (resumed.status_code, resumed.data, resumed.headers["Content-Range"]) == (
        206,
        b"ta",
        "bytes 2-3/4",
    )
    assert unchanged.status_code == 304


def test_download_backup_file_is_audited(tmp_path: Path) -> None:
    from pilot.core.bench import Bench
    from pilot.core.bench.audit_log import AuditLog

    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    client = _client(bench_root)

    client.get(
        "/api/v1/sites/site.localhost/backups/20240101_000000/files/"
        "20240101_000000-site.localhost-database.sql.gz/content"
    )

    entries = AuditLog(Bench(bench_root)).entries(entry_type="backup")
    assert entries[0]["event"] == "download"
    assert entries[0]["site"] == "site.localhost"
    assert entries[0]["timestamp"] == "20240101_000000"
    assert entries[0]["file"] == "20240101_000000-site.localhost-database.sql.gz"


def test_download_backup_file_rejects_a_timestamp_mismatch(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    _make_backup_file(bench_root, "site.localhost", "20240101_000000", "database.sql.gz")
    client = _client(bench_root)

    response = client.get(
        "/api/v1/sites/site.localhost/backups/20240102_000000/files/"
        "20240101_000000-site.localhost-database.sql.gz/content"
    )

    assert response.status_code == 422


def test_download_backup_file_rejects_a_dotfile(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    response = client.get("/api/v1/sites/site.localhost/backups/20240101_000000/files/.hidden/content")

    assert response.status_code == 422


def test_backup_download_links_returns_urls_directly(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)
    offsite = Mock()
    offsite.get_backup.return_value = {"database": "20240101_000000-database.sql.gz"}
    offsite.presigned_url.return_value = "https://bucket.example/signed"

    with patch(
        "pilot.integrations.s3.backups.OffsiteBackup.from_config",
        return_value=offsite,
    ):
        response = client.get("/api/v1/sites/site.localhost/backups/20240101_000000/download-links")

    assert response.status_code == 200
    assert response.get_json() == {"database": "https://bucket.example/signed"}


def test_backup_download_links_is_audited(tmp_path: Path) -> None:
    from pilot.core.bench import Bench
    from pilot.core.bench.audit_log import AuditLog

    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)
    offsite = Mock()
    offsite.get_backup.return_value = {"database": "20240101_000000-database.sql.gz"}
    offsite.presigned_url.return_value = "https://bucket.example/signed"

    with patch(
        "pilot.integrations.s3.backups.OffsiteBackup.from_config",
        return_value=offsite,
    ):
        client.get("/api/v1/sites/site.localhost/backups/20240101_000000/download-links")

    entries = AuditLog(Bench(bench_root)).entries(entry_type="backup")
    assert entries[0]["event"] == "download"
    assert entries[0]["site"] == "site.localhost"
    assert entries[0]["via"] == "s3"


def test_backup_schedule_put_returns_the_saved_resource(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    with (
        patch("pilot.managers.cron.CronManager.get_schedule", return_value="0 2 * * *"),
        patch("pilot.managers.cron.CronManager.set_schedule") as set_schedule,
    ):
        response = client.put(
            "/api/v1/sites/site.localhost/backup-schedule",
            json={"schedule": "0 2 * * *", "retention": {"scheme": "fifo", "keep_last": 5}},
        )

    assert response.status_code == 200
    body = response.get_json()
    assert body["schedule"] == "0 2 * * *"
    assert body["retention"]["keep_last"] == 5
    set_schedule.assert_called_once()


def test_backup_schedule_put_rejects_invalid_cron(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    response = client.put(
        "/api/v1/sites/site.localhost/backup-schedule",
        json={"schedule": "not-a-cron"},
    )

    assert response.status_code == 422


def test_a_custom_schedule_replaces_the_default_policy(tmp_path: Path) -> None:
    from pilot.config import BackupConfig
    from pilot.config.site_backup import read_retention, write_retention

    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    site_config = bench_root / "sites" / "site.localhost" / "site_config.json"
    write_retention(site_config, BackupConfig(keep_weekly=4, keep_yearly=10, calendar_rotation=True))
    client = _client(bench_root)
    with (
        patch("pilot.managers.cron.CronManager.get_schedule", return_value="0 2 * * *"),
        patch("pilot.managers.cron.CronManager.set_schedule"),
    ):
        response = client.put(
            "/api/v1/sites/site.localhost/backup-schedule",
            json={"schedule": "0 2 * * *", "retention": {"scheme": "fifo", "keep_last": 3}},
        )

    assert response.status_code == 200
    assert read_retention(site_config) == BackupConfig(scheme="fifo", keep_last=3)


def test_backup_schedule_delete_returns_no_content(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    with patch("pilot.managers.cron.CronManager.remove_schedule") as remove_schedule:
        response = client.delete("/api/v1/sites/site.localhost/backup-schedule")

    assert response.status_code == 204
    assert response.data == b""
    remove_schedule.assert_called_once_with("site.localhost")


def test_backup_schedule_reports_missing_cron(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)

    with patch("shutil.which", return_value=None):
        response = client.put("/api/v1/sites/site.localhost/backup-schedule", json={"schedule": "0 2 * * *"})

    assert response.status_code == 503
    error = response.get_json()["error"]
    assert error["code"] == "cron_unavailable"
    assert "Install cron" in error["message"]


def test_list_backups_reports_the_size_of_an_uploaded_file(tmp_path: Path) -> None:
    """The local copy is gone after upload, so the size comes from the bucket."""
    bench_root = tmp_path / "benches" / "current"
    _make_site(bench_root, "site.localhost")
    client = _client(bench_root)
    offsite = Mock()
    offsite.list_backups.return_value = {"20240101_000000": {"database": "20240101_000000-database.sql.gz"}}
    offsite.get_file_sizes.return_value = {"20240101_000000-database.sql.gz": 2048}

    with (
        patch("pilot.config.s3.S3Config.is_configured", new_callable=PropertyMock, return_value=True),
        patch("pilot.integrations.s3.backups.OffsiteBackup.from_config", return_value=offsite),
    ):
        response = client.get("/api/v1/sites/site.localhost/backups")

    assert response.get_json()[0]["files"][0]["size_bytes"] == 2048
    offsite.get_file_sizes.assert_called_once_with("site.localhost", "20240101_000000")
