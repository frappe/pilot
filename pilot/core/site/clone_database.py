from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError, CommandError
from pilot.internal.command import run_command

if TYPE_CHECKING:
    from pathlib import Path


def stream_database(dump: list[str], restore: list[str], source_env: dict, target_env: dict) -> None:
    """Stream SQL without a dump file; neither side may fail silently."""
    processes = []
    try:
        producer = subprocess.Popen(dump, stdout=subprocess.PIPE, env=source_env)
        processes.append(producer)
        assert producer.stdout is not None
        try:
            consumer = subprocess.Popen(restore, stdin=producer.stdout, env=target_env)
            processes.append(consumer)
        finally:
            producer.stdout.close()
        imported = consumer.wait()
        dumped = producer.wait()
        if dumped or imported:
            raise BenchError(f"Database clone failed (dump exit {dumped}, import exit {imported}).")
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


class SiteDatabaseClone:
    def __init__(self, source, destination, config: dict) -> None:
        self.source = source
        self.destination = destination
        self.config = config

    def run(self) -> None:
        """Copy the source database into the new database."""
        import json

        original = json.loads((self.source.path / "site_config.json").read_text())
        db_type = self.config["db_type"]
        if db_type == "postgres":
            self.postgres(original)
        elif db_type == "sqlite":
            self.sqlite(original)
        else:
            self.mariadb(original)

    def cleanup(self) -> None:
        """Drop only the generated destination database and its login."""
        name = self.generated_database_name
        db_type = self.config["db_type"]
        if db_type == "sqlite":
            db_dir = self.destination.path / "db"
            for suffix in ("", "-wal", "-shm", "-journal"):
                (db_dir / f"{name}.db{suffix}").unlink(missing_ok=True)
            return
        if db_type == "postgres":
            self.postgres_admin_sql(f'DROP DATABASE IF EXISTS "{name}";\nDROP ROLE IF EXISTS "{name}";')
        else:
            from pilot.managers.database import MariaDBManager

            MariaDBManager(self.destination.bench.config.mariadb).run_admin_sql(
                f"DROP DATABASE IF EXISTS `{name}`;\nDROP USER IF EXISTS '{name}'@'%';"
            )

    def sqlite(self, original: dict) -> None:
        """Back up the source SQLite database atomically into the destination site."""
        source_db_name = original.get("db_name") or self.source.config.name
        target_db_name = self.generated_database_name
        raw_source_dir = self.source.path / "db"
        source_db = raw_source_dir / f"{source_db_name}.db"
        if (
            raw_source_dir.is_symlink()
            or source_db.is_symlink()
            or not source_db.is_file()
            or source_db.resolve().parent != raw_source_dir.resolve()
        ):
            raise BenchError(f"Source SQLite database not found: {source_db}")
        target_db_dir = self.destination.path / "db"
        target_db_dir.mkdir(mode=0o700, exist_ok=True)
        target_db = target_db_dir / f"{target_db_name}.db"
        source_uri = f"{source_db.as_uri()}?mode=ro"
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as src,
            closing(sqlite3.connect(target_db)) as dst,
        ):
            dst.execute("PRAGMA synchronous=OFF")
            dst.execute("PRAGMA journal_mode=OFF")
            src.backup(dst)
        self.fsync_path(target_db)
        self.fsync_path(target_db_dir)

    @staticmethod
    def fsync_path(path: Path) -> None:
        """Flush a file or directory descriptor to storage for crash safety."""
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) if path.is_dir() else os.O_RDONLY
        fd = os.open(path, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @property
    def generated_database_name(self) -> str:
        """The new database name; raise unless this clone generated it."""
        name = self.config["db_name"]
        if not re.fullmatch(r"_[0-9a-f]{16}", name):
            raise BenchError("Refusing to modify a database not generated for this clone.")
        return name

    def mariadb(self, original: dict) -> None:
        """Create the MariaDB database and user, and stream the data."""
        from pilot.managers.database import MariaDBManager

        manager = MariaDBManager(self.destination.bench.config.mariadb)
        name = self.generated_database_name
        password = manager._sql_quote(self.config["db_password"])
        manager.run_admin_sql(
            f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
            f"CREATE USER '{name}'@'%' IDENTIFIED BY {password};\n"
            f"GRANT ALL PRIVILEGES ON `{name}`.* TO '{name}'@'%';"
        )
        source = self.mysql_args(original, self.source.bench)
        target = self.mysql_args(self.config, self.destination.bench)
        schema = self.get_parallel_schema(original, source)
        if schema:
            tables, sequences = schema
            with ThreadPoolExecutor(max_workers=4) as executor:
                jobs = [
                    executor.submit(
                        self.stream_mariadb,
                        original,
                        source,
                        target,
                        ("--no-data", "--skip-triggers", "--skip-add-drop-table"),
                        tables[index::4],
                    )
                    for index in range(4)
                ]
                for imported in jobs:
                    imported.result()
            self.stream_mariadb(
                original,
                source,
                target,
                ("--no-create-info", "--no-autocommit"),
            )
            if sequences:
                self.stream_mariadb(original, source, target, ("--no-data", "--skip-triggers"), sequences)
        else:
            self.stream_mariadb(original, source, target)

    @staticmethod
    def get_parallel_schema(original: dict, source: list[str]) -> tuple[list[str], list[str]] | None:
        """The tables and sequences to copy in parallel, or None when that is not safe."""
        query = (
            "SELECT (SELECT COUNT(*) FROM information_schema.REFERENTIAL_CONSTRAINTS "
            "WHERE CONSTRAINT_SCHEMA = DATABASE()) + "
            "(SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()) + "
            "(SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND LOWER(COLUMN_DEFAULT) LIKE '%nextval%'); "
            "SELECT TABLE_NAME, TABLE_TYPE, ENGINE FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME;"
        )
        try:
            result = run_command(
                [
                    "mariadb",
                    *source,
                    "--batch",
                    "--skip-column-names",
                    "--execute",
                    query,
                    "--",
                    original["db_name"],
                ],
                env={**os.environ, "MYSQL_PWD": original["db_password"]},
                timeout=5,
            )
            output = result.stdout.decode().splitlines()
        except (CommandError, OSError, UnicodeError):
            return None
        return SiteDatabaseClone.parse_parallel_schema(output)

    @staticmethod
    def parse_parallel_schema(output: list[str]) -> tuple[list[str], list[str]] | None:
        """The tables and sequences from the schema query, or None when not safe."""
        if not output or output[0] != "0" or len(output) < 17:
            return None
        tables: list[str] = []
        sequences: list[str] = []
        for row in output[1:]:
            fields = row.split("\t")
            if not SiteDatabaseClone.is_parallel_table(fields):
                return None
            (sequences if fields[1] == "SEQUENCE" else tables).append(fields[0])
        return (tables, sequences) if len(tables) >= 16 else None

    @staticmethod
    def is_parallel_table(fields: list[str]) -> bool:
        """Whether a schema row is a plain table or sequence that can be copied alone."""
        return (
            len(fields) == 3
            and fields[1] in ("BASE TABLE", "SEQUENCE")
            and fields[2] in ("InnoDB", "MyISAM")
            and "\\" not in fields[0]
        )

    def stream_mariadb(self, original, source, target, options=(), tables=()) -> None:
        """Pipe mariadb-dump of the source into the target."""
        stream_database(
            [
                "mariadb-dump",
                *source,
                "--single-transaction",
                "--quick",
                "--skip-lock-tables",
                *options,
                "--",
                original["db_name"],
                *tables,
            ],
            ["mariadb", *target, "--", self.config["db_name"]],
            {**os.environ, "MYSQL_PWD": original["db_password"]},
            {**os.environ, "MYSQL_PWD": self.config["db_password"]},
        )

    @staticmethod
    def mysql_args(config: dict, bench) -> list[str]:
        """The MariaDB client connection arguments."""
        args = ["--user", config.get("db_user") or config["db_name"]]
        socket = config.get("db_socket")
        if not socket and not (config.get("db_host") or config.get("db_port")):
            socket = bench.config.mariadb.socket_path
        if socket:
            return [*args, "--socket", socket]
        return [
            *args,
            "--host",
            config.get("db_host") or bench.config.mariadb.host,
            "--port",
            str(config.get("db_port") or bench.config.mariadb.port),
        ]

    def postgres(self, original: dict) -> None:
        """Create the PostgreSQL database and role, and stream the data."""
        from pilot.managers.database import PostgresManager

        name = self.generated_database_name
        settings = self.destination.bench.config.postgres
        psql = PostgresManager(settings).client_binary("psql")
        pg_dump = PostgresManager(self.source.bench.config.postgres).client_binary("pg_dump")
        password = self.config["db_password"].replace("'", "''")
        self.postgres_admin_sql(
            f"CREATE ROLE {name} LOGIN PASSWORD '{password}';\nCREATE DATABASE {name} OWNER {name};"
        )
        source = self.pg_args(original, self.source.bench)
        target = self.pg_args(self.config, self.destination.bench)
        stream_database(
            [pg_dump, *source, "--no-owner", "--no-privileges"],
            [psql, *target, "-v", "ON_ERROR_STOP=1"],
            {**os.environ, "PGPASSWORD": original["db_password"]},
            {**os.environ, "PGPASSWORD": self.config["db_password"]},
        )

    def postgres_admin_sql(self, sql: str) -> None:
        """Run SQL as the PostgreSQL admin user."""
        from pilot.managers.database import PostgresManager

        settings = self.destination.bench.config.postgres
        admin = [
            PostgresManager(settings).client_binary("psql"),
            "-h",
            settings.host,
            "-p",
            str(settings.port),
            "-U",
            settings.admin_user,
            "-d",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
        ]
        subprocess.run(
            admin,
            input=sql,
            text=True,
            check=True,
            env={**os.environ, "PGPASSWORD": settings.root_password},
        )

    @staticmethod
    def pg_args(config: dict, bench) -> list[str]:
        """The PostgreSQL client connection arguments."""
        return [
            "-h",
            config.get("db_host") or bench.config.postgres.host,
            "-p",
            str(config.get("db_port") or bench.config.postgres.port),
            "-U",
            config.get("db_user") or config["db_name"],
            "-d",
            config["db_name"],
        ]
