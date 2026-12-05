from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from pilot.exceptions import BenchError, CommandError
from pilot.internal.command import run_command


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
        if self.config["db_type"] == "sqlite":
            db_dir = self.destination.path / "db"
            if db_dir.is_symlink():
                db_dir.unlink(missing_ok=True)
            else:
                shutil.rmtree(db_dir, ignore_errors=True)
            return
        name = self.generated_database_name
        if self.config["db_type"] == "postgres":
            self.postgres_admin_sql(f'DROP DATABASE IF EXISTS "{name}";\nDROP ROLE IF EXISTS "{name}";')
        else:
            from pilot.managers.database import MariaDBManager

            MariaDBManager(self.destination.bench.config.mariadb).run_admin_sql(
                f"DROP DATABASE IF EXISTS `{name}`;\nDROP USER IF EXISTS '{name}'@'%';"
            )

    def sqlite(self, original: dict, tmpfs_root: Path | None = None) -> Path | None:
        """Back up the source SQLite database atomically into the clone's unique db_name."""
        source_db_name = original["db_name"]
        target_db_name = self.config["db_name"]
        source_db = self.source.path / "db" / f"{source_db_name}.db"
        if not source_db.is_file():
            raise BenchError(f"Source SQLite database not found: {source_db}")

        tmpfs_site_dir: Path | None = None
        if tmpfs_root is not None:
            tmpfs_site_dir = tmpfs_root / self.destination.config.name
            target_db_dir = tmpfs_site_dir / "db"
            if tmpfs_site_dir.exists() or tmpfs_site_dir.is_symlink():
                raise BenchError(f"Target tmpfs database path already exists: {tmpfs_site_dir}")
            tmpfs_site_dir.mkdir(mode=0o700)
            target_db_dir.mkdir(mode=0o700)
            (self.destination.path / "db").symlink_to(target_db_dir)
        else:
            target_db_dir = self.destination.path / "db"
            target_db_dir.mkdir(mode=0o700)

        target_db = target_db_dir / f"{target_db_name}.db"
        try:
            with closing(sqlite3.connect(source_db)) as src, closing(sqlite3.connect(target_db)) as dst:
                src.backup(dst)
        except BaseException:
            if tmpfs_site_dir is not None:
                shutil.rmtree(tmpfs_site_dir, ignore_errors=True)
            raise
        return tmpfs_site_dir

    @classmethod
    def dump_mariadb_to_file(cls, original: dict, source_bench, output: Path) -> None:
        """Dump a MariaDB database once into a SQL file for reuse across parallel clones."""
        source = cls.mysql_args(original, source_bench)
        command = [
            "mariadb-dump",
            *source,
            "--single-transaction",
            "--quick",
            "--skip-lock-tables",
            "--",
            original["db_name"],
        ]
        with output.open("wb") as handle:
            result = subprocess.run(
                command,
                stdout=handle,
                env={**os.environ, "MYSQL_PWD": original["db_password"]},
                check=False,
            )
        if result.returncode != 0:
            raise BenchError(f"mariadb-dump failed with exit code {result.returncode}.")

    def create_mariadb_database(self) -> str:
        """Create the generated MariaDB database and its user login."""
        from pilot.managers.database import MariaDBManager

        manager = MariaDBManager(self.destination.bench.config.mariadb)
        name = self.generated_database_name
        password = manager._sql_quote(self.config["db_password"])
        manager.run_admin_sql(
            f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
            f"CREATE USER '{name}'@'%' IDENTIFIED BY {password};\n"
            f"GRANT ALL PRIVILEGES ON `{name}`.* TO '{name}'@'%';"
        )
        return name

    def restore_mariadb_from_file(self, dump_path: Path) -> None:
        """Create the MariaDB database and user, then import an existing SQL dump file."""
        name = self.create_mariadb_database()
        target = self.mysql_args(self.config, self.destination.bench)
        with dump_path.open("rb") as handle:
            result = subprocess.run(
                ["mariadb", *target, "--", name],
                stdin=handle,
                env={**os.environ, "MYSQL_PWD": self.config["db_password"]},
                check=False,
            )
        if result.returncode != 0:
            raise BenchError(f"mariadb import failed for {name} with exit code {result.returncode}.")

    @property
    def generated_database_name(self) -> str:
        """The new database name; raise unless this clone generated it."""
        name = self.config["db_name"]
        if not re.fullmatch(r"_[0-9a-f]{16}", name):
            raise BenchError("Refusing to modify a database not generated for this clone.")
        return name

    def mariadb(self, original: dict) -> None:
        """Create the MariaDB database and user, and stream the data."""
        self.create_mariadb_database()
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
