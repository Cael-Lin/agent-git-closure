from collections.abc import Iterator
from contextlib import closing, contextmanager

import psycopg
from psycopg.rows import dict_row

from agent_git_closure.app.settings import Settings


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
