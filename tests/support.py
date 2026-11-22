import unittest
from uuid import uuid4

from psycopg import sql

from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import connect_database
from agent_git_closure.db.issue_store import IssueStore
from agent_git_closure.db.migrate import migrate_database
from agent_git_closure.integrations.github.models import Issue, Repository


def issue_payload(number=1, **overrides):
    # 构造用于协议和数据库测试的问题快照。
    return {
        "id": 100 + number,
        "number": number,
        "title": f"问题 {number}",
        "body": "复现说明",
        "state": "open",
        "html_url": f"https://github.com/example/project/issues/{number}",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        **overrides,
    }


class PostgresTestCase(unittest.TestCase):
    # 每个测试使用独立 schema，不读写部署业务表。

    def setUp(self):
        # 连接真实 PostgreSQL 并建立随机测试 schema。
        self.settings = self.new_schema()
        migrate_database(self.settings)
        self.store = IssueStore(self.settings)
        self.repository = Repository(id=1, full_name="example/project")
        self.issue = Issue.model_validate(issue_payload())

    def new_schema(self):
        # 建立只属于当前测试的 schema，并注册清理。
        settings = Settings()
        name = "agc_test_" + uuid4().hex
        with connect_database(settings) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        self.addCleanup(self.drop_schema, settings, name)
        return settings.model_copy(update={"database_schema": name})

    def drop_schema(self, settings, name):
        # 只删除测试自己创建的随机 schema。
        with connect_database(settings) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))

    def count(self, table):
        # 读取隔离 schema 内的记录数量。
        with self.store.connect() as connection:
            return connection.execute(
                sql.SQL("SELECT count(*) AS count FROM {}").format(sql.Identifier(table))
            ).fetchone()["count"]
