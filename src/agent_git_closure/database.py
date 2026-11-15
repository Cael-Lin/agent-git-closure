import hashlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from importlib.resources import files

import psycopg
from psycopg.rows import dict_row

from agent_git_closure.config import Settings

# 按版本顺序执行迁移；校验值阻止已有数据库误用不同的表结构。
MIGRATIONS = ("001_issue_store.sql", "002_business_ids.sql")


class DatabaseError(Exception):
    # 表示可以安全展示的数据库配置或版本错误。
    pass


@contextmanager
def connect_database(settings: Settings) -> Iterator[psycopg.Connection]:
    # 创建单次事务连接，正常退出时提交，异常时回滚，最后关闭连接。
    password = settings.database_password
    with closing(
        psycopg.connect(
            host=settings.database_host,
            port=settings.database_port,
            dbname=settings.database_name,
            user=settings.database_user or None,
            password=password.get_secret_value() if password else None,
            connect_timeout=settings.database_connect_timeout_seconds,
            options=(
                f"-c search_path={settings.database_schema} -c timezone=UTC "
                f"-c statement_timeout={settings.database_statement_timeout_ms} "
                f"-c lock_timeout={settings.database_lock_timeout_ms}"
            ),
            row_factory=dict_row,
        )
    ) as connection:
        # 驱动提交失败时可能跳过自身关闭逻辑，外层仍须释放连接。
        with connection:
            yield connection


def migration_sources() -> list[tuple[int, str, str]]:
    # 读取随包分发的版本 SQL 及其校验值。
    directory = files("agent_git_closure").joinpath("migrations")
    result = []
    for version, name in enumerate(MIGRATIONS, start=1):
        source = directory.joinpath(name).read_text(encoding="utf-8")
        result.append((version, source, hashlib.sha256(source.encode()).hexdigest()))
    return result


def verify_versions(connection: psycopg.Connection, *, require_all: bool) -> set[int]:
    # 拒绝未知或被修改的迁移，按需检查是否已升级到当前版本。
    rows = connection.execute("SELECT version, checksum FROM agc_schema_migrations").fetchall()
    expected = {version: checksum for version, _, checksum in migration_sources()}
    applied = {row["version"]: row["checksum"] for row in rows}
    # 未知版本或校验值不符时停止，避免不同部署对同一表结构作出不同假设。
    if any(expected.get(version) != checksum for version, checksum in applied.items()):
        raise DatabaseError("数据库版本与程序不一致；请核对迁移文件和部署版本")
    if require_all and applied.keys() != expected.keys():
        raise DatabaseError("数据库尚未完成迁移；请先执行 db migrate")
    return set(applied)


def migrate_database(settings: Settings) -> list[int]:
    # 串行应用版本 SQL，让表结构与版本记录在同一事务提交。
    changed = []
    with connect_database(settings) as connection:
        # 锁覆盖迁移表创建和所有版本，避免两个进程同时升级。
        connection.execute("SELECT pg_advisory_xact_lock(814290142)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS agc_schema_migrations (
                version INTEGER PRIMARY KEY,
                checksum TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        applied = verify_versions(connection, require_all=False)
        # 表结构和版本记录共用当前事务，任一版本失败都会一起回滚。
        for version, source, checksum in migration_sources():
            if version not in applied:
                connection.execute(source)
                connection.execute(
                    "INSERT INTO agc_schema_migrations (version, checksum) VALUES (%s, %s)",
                    (version, checksum),
                )
                changed.append(version)
    return changed
