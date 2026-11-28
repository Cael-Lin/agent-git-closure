import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import psycopg
from psycopg import sql

from agent_git_closure.db.connection import connect_database
from agent_git_closure.db.issue_store import INSTANCE, IssueStore
from agent_git_closure.db.migrate import migrate_database, migration_sources
from agent_git_closure.integrations.github.models import Issue, Repository
from tests.support import PostgresTestCase, issue_payload

BUSINESS_KEYS = {
    "agc_repositories": ["instance", "repository_id"],
    "agc_issues": ["instance", "repository_id", "number"],
    "agc_deliveries": ["instance", "delivery_id"],
    "agc_issue_sync_state": ["instance", "repository_id"],
}
UNIQUE_NAMES = {
    "agc_repositories": "agc_repositories_identity_key",
    "agc_issues": "agc_issues_identity_key",
    "agc_deliveries": "agc_deliveries_identity_key",
    "agc_issue_sync_state": "agc_issue_sync_state_identity_key",
}


class BusinessIdMigrationTests(PostgresTestCase):
    def setUp(self):
        # 先准备空 schema，让每个测试自己选择初始化或存量升级。
        self.settings = self.new_schema()
        self.store = IssueStore(self.settings)
        self.repository = Repository(id=1, full_name="example/project")
        self.issue = Issue.model_validate(issue_payload())

    def seed_v1(self):
        # 仅应用首版，再写入同号问题、非空游标和未完成的同步请求。
        with patch(
            "agent_git_closure.db.migrate.migration_sources",
            return_value=migration_sources()[:1],
        ):
            self.assertEqual(migrate_database(self.settings), [1])
        for repository in [self.repository, Repository(id=2, full_name="example/other")]:
            self.store.save_delivery(repository, self.issue, f"delivery-{repository.id}")
            with self.store.connect() as connection:
                connection.execute(
                    "UPDATE agc_issue_sync_state SET sync_cursor=%s, requested=%s, completed=%s "
                    "WHERE instance=%s AND repository_id=%s",
                    (
                        datetime(2026, 1, repository.id + 1, tzinfo=UTC),
                        repository.id + 5,
                        repository.id + 1,
                        INSTANCE,
                        repository.id,
                    ),
                )

    def business_rows(self):
        # 按业务键排序，读取四张表的全部列以比较升级前后的值。
        with self.store.connect() as connection:
            return {
                table: connection.execute(
                    sql.SQL("SELECT * FROM {} ORDER BY {}").format(
                        sql.Identifier(table),
                        sql.SQL(", ").join(map(sql.Identifier, keys)),
                    )
                ).fetchall()
                for table, keys in BUSINESS_KEYS.items()
            }

    def foreign_keys(self):
        # 读取外键名称、关联列和延迟属性，避免升级时改变业务关联。
        with self.store.connect() as connection:
            return connection.execute(
                "SELECT conname, pg_get_constraintdef(oid) AS definition, "
                "condeferrable, condeferred FROM pg_constraint "
                "WHERE connamespace=%s::regnamespace AND contype='f' ORDER BY conname",
                (self.settings.database_schema,),
            ).fetchall()

    def test_empty_database_uses_identity_primary_keys_and_business_unique_keys(self):
        # 空库的四张业务表使用自增主键，迁移记录仍用版本号作主键。
        self.assertEqual(migrate_database(self.settings), [1, 2, 3])
        with self.store.connect() as connection:
            for table, keys in BUSINESS_KEYS.items():
                with self.subTest(table=table):
                    identity = connection.execute(
                        "SELECT data_type, identity_generation, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema=%s AND table_name=%s AND column_name='id'",
                        (self.settings.database_schema, table),
                    ).fetchone()
                    self.assertEqual(
                        identity,
                        {
                            "data_type": "bigint",
                            "identity_generation": "ALWAYS",
                            "is_nullable": "NO",
                        },
                    )
                    constraints = connection.execute(
                        "SELECT conname, contype, "
                        "ARRAY(SELECT attname FROM unnest(conkey) WITH ORDINALITY AS k(num, pos) "
                        "JOIN pg_attribute ON attrelid=conrelid AND attnum=k.num "
                        "ORDER BY k.pos) AS columns "
                        "FROM pg_constraint WHERE conrelid=%s::regclass AND contype IN ('p', 'u')",
                        (table,),
                    ).fetchall()
                    self.assertEqual(
                        [row["columns"] for row in constraints if row["contype"] == "p"],
                        [["id"]],
                    )
                    self.assertEqual(
                        [row for row in constraints if row["contype"] == "u"],
                        [{"conname": UNIQUE_NAMES[table], "contype": "u", "columns": keys}],
                    )
            columns = connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name='agc_schema_migrations'",
                (self.settings.database_schema,),
            ).fetchall()
            primary = connection.execute(
                "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint "
                "WHERE conrelid='agc_schema_migrations'::regclass AND contype='p'"
            ).fetchone()
        self.assertNotIn({"column_name": "id"}, columns)
        self.assertEqual(primary, {"definition": "PRIMARY KEY (version)"})
        self.store.save_delivery(self.repository, self.issue, "first")
        for rows in self.business_rows().values():
            self.assertGreater(rows[0]["id"], 0)

    def test_v1_upgrade_preserves_every_old_value_and_generates_new_ids(self):
        # 旧列逐值保留，已有行和升级后新增行都有正数且不重复的 ID。
        self.seed_v1()
        before = self.business_rows()
        with self.store.connect() as connection:
            version = connection.execute("SELECT * FROM agc_schema_migrations").fetchone()
        self.assertEqual(migrate_database(self.settings), [2, 3])
        self.store.check_ready()
        after = self.business_rows()
        for table, rows in after.items():
            with self.subTest(table=table):
                self.assertEqual(
                    [{k: v for k, v in row.items() if k != "id"} for row in rows], before[table]
                )
                ids = [row["id"] for row in rows]
                self.assertTrue(all(value > 0 for value in ids))
                self.assertEqual(len(ids), len(set(ids)))
        with self.store.connect() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT * FROM agc_schema_migrations WHERE version=1"
                ).fetchone(),
                version,
            )
        self.store.save_delivery(Repository(id=3, full_name="example/third"), self.issue, "third")
        for table, rows in self.business_rows().items():
            self.assertEqual(len(rows), len(after[table]) + 1)
            self.assertEqual(len({row["id"] for row in rows}), len(rows))
            self.assertGreater(rows[-1]["id"], max(row["id"] for row in after[table]))

    def test_updates_redelivery_rename_and_sync_keep_existing_ids(self):
        # 快照更新、重投、仓库改名和同步计数变化都沿用已有行的 ID。
        self.seed_v1()
        migrate_database(self.settings)
        before = self.business_rows()
        renamed = self.repository.model_copy(update={"full_name": "example/renamed"})
        updated = self.issue.model_copy(
            update={"title": "更新后", "updated_at": self.issue.updated_at + timedelta(days=1)}
        )
        self.assertFalse(self.store.save_delivery(renamed, updated, "delivery-1"))
        self.assertTrue(self.store.save_delivery(renamed, updated, "updated"))
        self.store.save_issue_page(renamed, [updated])
        self.store.request_sync(renamed)
        self.store.finish_sync(renamed, self.store.sync_state(renamed))
        for table, rows in self.business_rows().items():
            keys = BUSINESS_KEYS[table]
            current = {tuple(row[key] for key in keys): row["id"] for row in rows}
            for row in before[table]:
                self.assertEqual(current[tuple(row[key] for key in keys)], row["id"])
        self.assertEqual(self.store.list_issues()[0]["issue"]["title"], "更新后")
        self.assertEqual(self.store.list_issues()[0]["repository"], renamed.full_name)

    def test_business_keys_still_reject_duplicate_rows(self):
        # 不提供内部 ID 的重复业务身份仍由唯一约束拒绝。
        self.seed_v1()
        before = self.business_rows()
        migrate_database(self.settings)
        for table, rows in before.items():
            with self.subTest(table=table):
                columns = sql.SQL(", ").join(map(sql.Identifier, rows[0]))
                with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
                    with self.store.connect() as connection:
                        connection.execute(
                            sql.SQL("INSERT INTO {} ({}) SELECT {} FROM {} LIMIT 1").format(
                                sql.Identifier(table), columns, columns, sql.Identifier(table)
                            )
                        )
                self.assertEqual(caught.exception.diag.constraint_name, UNIQUE_NAMES[table])

    def test_upgrade_keeps_foreign_keys_and_delivery_can_precede_issue(self):
        # 外键名称和关联列不变，delivery 仍允许先写并在提交时检查。
        self.seed_v1()
        before = self.foreign_keys()
        self.assertEqual(len(before), 3)
        migrate_database(self.settings)
        after = self.foreign_keys()
        # 版本 3 新增任务外键，原有三条外键的名称、列和延迟属性保持不变。
        self.assertEqual([fk for fk in after if fk["conname"] != "agc_tasks_issue_fkey"], before)
        self.assertEqual(
            [fk["conname"] for fk in after if fk["conname"] == "agc_tasks_issue_fkey"],
            ["agc_tasks_issue_fkey"],
        )
        with self.store.connect() as connection:
            connection.execute(
                "INSERT INTO agc_deliveries (instance, delivery_id, repository_id, issue_number) "
                "VALUES (%s, 'before-issue', 1, 2)",
                (INSTANCE,),
            )
            self.store._issue(connection, 1, Issue.model_validate(issue_payload(2)))
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.store.connect() as connection:
                connection.execute(
                    "INSERT INTO agc_deliveries "
                    "(instance, delivery_id, repository_id, issue_number) "
                    "VALUES (%s, 'missing-issue', 1, 999)",
                    (INSTANCE,),
                )
        for statement in [
            "INSERT INTO agc_issues (instance, repository_id, number, updated_at, snapshot) "
            "VALUES (%s, 999, 1, CURRENT_TIMESTAMP, '{}')",
            "INSERT INTO agc_issue_sync_state (instance, repository_id) VALUES (%s, 999)",
        ]:
            with self.subTest(statement=statement):
                with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                    with self.store.connect() as connection:
                        connection.execute(statement, (INSTANCE,))

    def test_failed_v2_upgrade_restores_v1_and_can_retry(self):
        # 第二版中途失败时，表结构、旧数据和版本记录一起回到升级前。
        self.seed_v1()
        before = self.business_rows()
        foreign_keys = self.foreign_keys()
        sources = migration_sources()
        version, source, checksum = sources[1]
        statements = source.split(";")
        midpoint = len(statements) // 2
        broken = ";".join(statements[:midpoint]) + "; SELECT 1 / 0;"
        with patch(
            "agent_git_closure.db.migrate.migration_sources",
            return_value=[sources[0], (version, broken, checksum)],
        ):
            with self.assertRaises(psycopg.errors.DivisionByZero):
                migrate_database(self.settings)
        self.assertEqual(self.business_rows(), before)
        self.assertEqual(self.foreign_keys(), foreign_keys)
        with connect_database(self.settings) as connection:
            self.assertEqual(
                connection.execute("SELECT version FROM agc_schema_migrations").fetchall(),
                [{"version": 1}],
            )
        self.assertEqual(migrate_database(self.settings), [2, 3])
        self.store.check_ready()

    def test_concurrent_v1_upgrades_apply_v2_once(self):
        # 多连接升级同一个存量库时，只有一条连接实际执行第二版。
        self.seed_v1()
        before = self.business_rows()
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(migrate_database, [self.settings] * 4))
        self.assertEqual(results.count([2, 3]), 1)
        self.assertEqual(results.count([]), 3)
        for table, rows in self.business_rows().items():
            self.assertEqual(
                [{k: v for k, v in row.items() if k != "id"} for row in rows], before[table]
            )
        self.store.check_ready()


if __name__ == "__main__":
    unittest.main()
