import unittest
from unittest.mock import patch

import psycopg

from agent_git_closure.db.issue_store import INSTANCE, IssueStore
from agent_git_closure.db.migrate import migrate_database, migration_sources
from agent_git_closure.db.task_store import TaskStore
from tests.support import PostgresTestCase

NEW_TABLES = ("agc_task_rounds", "agc_agent_runs", "agc_task_checks")
ACTIVE_STATUSES = (
    "queued",
    "running",
    "triaging",
    "needs_human",
    "preparing",
    "reproducing",
    "coding",
    "testing",
    "reviewing",
    "publishing",
)
TERMINAL_STATUSES = ("succeeded", "change_opened", "failed", "cancelled")


class ExecutorFlowMigrationTests(PostgresTestCase):
    def setUp(self):
        # 准备仓库和两个 issue 快照，供升级与约束测试插入任务。
        super().setUp()
        self.store.save_issue_page(
            self.repository,
            [self.issue, self.issue.model_copy(update={"number": 2})],
        )

    def seed_version_3(self):
        # 只应用前三版，模拟已有基线任务的存量库。
        settings = self.new_schema()
        sources = migration_sources()
        with patch(
            "agent_git_closure.db.migrate.migration_sources",
            return_value=sources[:3],
        ):
            self.assertEqual(migrate_database(settings), [1, 2, 3])
        IssueStore(settings).save_issue_page(self.repository, [self.issue])
        # 旧库还没有新索引，直接用版本 3 的列写入任务；新版 TaskStore 要在迁移后才能用。
        with IssueStore(settings).connect() as connection:
            task_id = connection.execute(
                """INSERT INTO agc_tasks (
                       instance, repository_id, issue_number, status, image, checks,
                       check_timeout_seconds, created_at, updated_at
                   ) VALUES (%s, 1, 1, 'queued', 'node:22', '["true"]'::jsonb, 30, now(), now())
                   RETURNING id""",
                (INSTANCE,),
            ).fetchone()["id"]
        return settings, task_id

    def task_row(self, settings, task_id):
        # 读取任务全部列，用于比较升级前后保留的值。
        with IssueStore(settings).connect() as connection:
            return connection.execute("SELECT * FROM agc_tasks WHERE id=%s", (task_id,)).fetchone()

    def create_agent_task(self, issue_number=1):
        # 先按基线入口创建任务，再切换到 agent 流程，避免测试绕过外键。
        task, _ = TaskStore(self.settings).create(
            "example/project", issue_number, "node:22", ["true"], 30
        )
        with self.store.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET flow='agent', config_snapshot='{"schema_version": 1}'::jsonb
                    WHERE id=%s""",
                (task.id,),
            )
        return task

    def insert_task(self, connection, status, issue_number=1):
        # 直接插入任务，用来验证活动任务唯一索引本身。
        return connection.execute(
            """INSERT INTO agc_tasks (
                   instance, repository_id, issue_number, status, image, checks,
                   check_timeout_seconds, created_at, updated_at
               ) VALUES (%s, 1, %s, %s, 'node:22', '["true"]'::jsonb, 30, now(), now())
               RETURNING id""",
            (INSTANCE, issue_number, status),
        ).fetchone()["id"]

    def insert_round(self, connection, task_id, number=1, status="coding", trigger="initial"):
        # 写入轮次，约束冲突由调用方断言。
        return connection.execute(
            """INSERT INTO agc_task_rounds (
                   task_id, round_number, trigger, status, base_sha, started_at
               ) VALUES (%s, %s, %s, %s, %s, now()) RETURNING id""",
            (task_id, number, trigger, status, "a" * 40),
        ).fetchone()["id"]

    def test_empty_database_creates_executor_flow_columns_and_tables(self):
        # 空库升级后，旧任务列有默认值，新子表和索引都带 agc_ 前缀。
        with self.store.connect() as connection:
            columns = {
                row["column_name"]: row
                for row in connection.execute(
                    "SELECT column_name, column_default, is_nullable "
                    "FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name='agc_tasks'",
                    (self.settings.database_schema,),
                ).fetchall()
            }
            tables = {
                row["tablename"]
                for row in connection.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=%s",
                    (self.settings.database_schema,),
                ).fetchall()
            }
            constraints = connection.execute(
                "SELECT conname FROM pg_constraint WHERE connamespace=%s::regnamespace",
                (self.settings.database_schema,),
            ).fetchall()
            indexes = connection.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname=%s",
                (self.settings.database_schema,),
            ).fetchall()

        self.assertTrue(set(NEW_TABLES).issubset(tables))
        self.assertEqual(columns["flow"]["column_default"], "'baseline'::text")
        self.assertEqual(columns["flow"]["is_nullable"], "NO")
        self.assertEqual(columns["current_round"]["column_default"], "0")
        self.assertEqual(columns["used_cost_usd"]["column_default"], "0")
        self.assertEqual(columns["config_snapshot"]["is_nullable"], "YES")
        self.assertTrue(all(row["conname"].startswith("agc_") for row in constraints))
        self.assertTrue(all(row["indexname"].startswith("agc_") for row in indexes))

    def test_upgrade_from_version_3_preserves_task_and_accepts_new_statuses(self):
        # 升级保留旧任务的全部原值，新增列取默认值，旧状态和人工处理都可使用。
        settings, task_id = self.seed_version_3()
        before = self.task_row(settings, task_id)
        self.assertEqual(migrate_database(settings), [4])
        after = self.task_row(settings, task_id)

        self.assertEqual(
            {key: after[key] for key in before},
            before,
        )
        self.assertEqual(after["flow"], "baseline")
        self.assertIsNone(after["config_snapshot"])
        self.assertEqual(after["current_round"], 0)
        self.assertEqual(after["used_cost_usd"], 0)
        self.assertIsNone(after["candidate_sha"])

        with IssueStore(settings).connect() as connection:
            connection.execute("UPDATE agc_tasks SET status='triaging' WHERE id=%s", (task_id,))
            connection.execute("UPDATE agc_tasks SET status='running' WHERE id=%s", (task_id,))
            with self.assertRaises(psycopg.errors.CheckViolation):
                connection.execute("UPDATE agc_tasks SET status='unknown' WHERE id=%s", (task_id,))
            connection.rollback()

        # 人工处理占用唯一键，结束旧任务后仍能通过原入口创建新任务。
        with IssueStore(settings).connect() as connection:
            connection.execute("UPDATE agc_tasks SET status='failed' WHERE id=%s", (task_id,))
        created, is_new = TaskStore(settings).create("example/project", 1, "node:22", ["true"], 30)
        self.assertTrue(is_new)
        with IssueStore(settings).connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET status='needs_human' WHERE id=%s", (created.id,)
            )
        reused, is_new = TaskStore(settings).create("example/project", 1, "node:22", ["true"], 30)
        self.assertFalse(is_new)
        self.assertEqual(reused.id, created.id)

    def test_agent_flow_requires_config_snapshot(self):
        # agent 任务必须有配置快照，baseline 任务保持为空。
        task, _ = TaskStore(self.settings).create("example/project", 1, "node:22", ["true"], 30)
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.store.connect() as connection:
                connection.execute("UPDATE agc_tasks SET flow='agent' WHERE id=%s", (task.id,))
        with self.store.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET flow='agent', config_snapshot='{"schema_version": 1}'::jsonb
                    WHERE id=%s""",
                (task.id,),
            )
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.store.connect() as connection:
                connection.execute(
                    "UPDATE agc_tasks SET config_snapshot=NULL WHERE id=%s", (task.id,)
                )

    def test_active_identity_index_covers_every_non_terminal_status(self):
        # 除四个终态外都占用唯一键；终态任务不阻止同一 issue 重新创建。
        task, _ = TaskStore(self.settings).create("example/project", 1, "node:22", ["true"], 30)
        for status in ACTIVE_STATUSES:
            with self.subTest(status=status):
                with self.store.connect() as connection:
                    connection.execute(
                        "UPDATE agc_tasks SET status=%s WHERE id=%s", (status, task.id)
                    )
                    with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
                        self.insert_task(connection, "queued")
                self.assertEqual(
                    caught.exception.diag.constraint_name,
                    "agc_tasks_active_identity_key",
                )

        for status in TERMINAL_STATUSES:
            with self.subTest(status=status):
                with self.store.connect() as connection:
                    connection.execute(
                        "UPDATE agc_tasks SET status=%s WHERE id=%s", (status, task.id)
                    )
                    inserted = self.insert_task(connection, "queued")
                    connection.execute("DELETE FROM agc_tasks WHERE id=%s", (inserted,))

    def test_round_and_agent_run_constraints(self):
        # 活动轮次、轮次编号、角色与轮次的对应关系都由数据库约束保证。
        task = self.create_agent_task()
        with self.store.connect() as connection:
            round_id = self.insert_round(connection, task.id)

        with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
            with self.store.connect() as connection:
                self.insert_round(connection, task.id, number=2)
        self.assertEqual(caught.exception.diag.constraint_name, "agc_task_rounds_active_key")
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.store.connect() as connection:
                self.insert_round(connection, task.id, number=3, trigger="unknown")
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.store.connect() as connection:
                self.insert_round(connection, task.id, number=4, status="unknown")

        with self.store.connect() as connection:
            connection.execute(
                "UPDATE agc_task_rounds SET status='succeeded', finished_at=now() WHERE id=%s",
                (round_id,),
            )
        with self.store.connect() as connection:
            second_round = self.insert_round(connection, task.id, number=2)
        with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
            with self.store.connect() as connection:
                self.insert_round(connection, task.id, number=1)
        self.assertEqual(
            caught.exception.diag.constraint_name,
            "agc_task_rounds_task_number_key",
        )

        with self.assertRaises(psycopg.errors.CheckViolation) as caught:
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_agent_runs (
                           task_id, round_id, role, attempt, status, model, started_at
                       ) VALUES (%s, %s, 'triage', 1, 'running', 'model', now())""",
                    (task.id, second_round),
                )
        self.assertEqual(
            caught.exception.diag.constraint_name,
            "agc_agent_runs_round_role_check",
        )
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_agent_runs (
                           task_id, role, attempt, status, model, started_at
                       ) VALUES (%s, 'development', 1, 'running', 'model', now())""",
                    (task.id,),
                )
        with self.store.connect() as connection:
            connection.execute(
                """INSERT INTO agc_agent_runs (
                       task_id, round_id, role, attempt, status, model, started_at
                   ) VALUES (%s, %s, 'development', 1, 'running', 'model', now())""",
                (task.id, second_round),
            )
        with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_agent_runs (
                           task_id, round_id, role, attempt, status, model, started_at
                       ) VALUES (%s, %s, 'development', 2, 'running', 'model', now())""",
                    (task.id, second_round),
                )
        self.assertEqual(caught.exception.diag.constraint_name, "agc_agent_runs_active_key")
        with self.store.connect() as connection:
            connection.execute(
                """INSERT INTO agc_agent_runs (
                       task_id, role, attempt, status, model, started_at
                   ) VALUES (%s, 'triage', 1, 'running', 'model', now())""",
                (task.id,),
            )

    def test_check_evidence_constraints_and_cascade(self):
        # 基线检查不挂轮次，候选检查必须挂当前任务的轮次；删除任务级联清理子表。
        task = self.create_agent_task()
        other = self.create_agent_task(issue_number=2)
        with self.store.connect() as connection:
            round_id = self.insert_round(connection, task.id)
        with self.store.connect() as connection:
            other_round = self.insert_round(connection, other.id)

        with self.assertRaises(psycopg.errors.CheckViolation) as caught:
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_task_checks (
                           task_id, round_id, scope, kind, sequence, command, commit_sha,
                           log_path, started_at
                       ) VALUES (%s, %s, 'baseline', 'install', 1, '["true"]'::jsonb,
                                 'abc', 'log', now())""",
                    (task.id, round_id),
                )
        self.assertEqual(
            caught.exception.diag.constraint_name,
            "agc_task_checks_round_scope_check",
        )
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_task_checks (
                           task_id, scope, kind, sequence, command, commit_sha,
                           log_path, started_at
                       ) VALUES (%s, 'candidate', 'verify', 1, '["true"]'::jsonb,
                                 'abc', 'log', now())""",
                    (task.id,),
                )

        with self.store.connect() as connection:
            connection.execute(
                """INSERT INTO agc_task_checks (
                       task_id, scope, kind, sequence, command, commit_sha,
                       log_path, started_at
                   ) VALUES (%s, 'baseline', 'install', 1, '["true"]'::jsonb,
                             'abc', 'log', now())""",
                (task.id,),
            )
        with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_task_checks (
                           task_id, scope, kind, sequence, command, commit_sha,
                           log_path, started_at
                       ) VALUES (%s, 'baseline', 'install', 1, '["true"]'::jsonb,
                                 'abc', 'log', now())""",
                    (task.id,),
                )
        self.assertEqual(
            caught.exception.diag.constraint_name,
            "agc_task_checks_identity_key",
        )

        with self.store.connect() as connection:
            connection.execute(
                """INSERT INTO agc_task_checks (
                       task_id, round_id, scope, kind, sequence, command, commit_sha,
                       log_path, started_at
                   ) VALUES (%s, %s, 'candidate', 'verify', 1, '["true"]'::jsonb,
                             'abc', 'log', now())""",
                (task.id, round_id),
            )
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.store.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_task_checks (
                           task_id, round_id, scope, kind, sequence, command, commit_sha,
                           log_path, started_at
                       ) VALUES (%s, %s, 'candidate', 'verify', 2, '["true"]'::jsonb,
                                 'abc', 'log', now())""",
                    (task.id, other_round),
                )

        with self.store.connect() as connection:
            connection.execute("DELETE FROM agc_tasks WHERE id=%s", (task.id,))
            counts = {
                table: connection.execute(
                    f"SELECT count(*) AS count FROM {table} WHERE task_id=%s", (task.id,)
                ).fetchone()["count"]
                for table in NEW_TABLES
            }
        self.assertEqual(counts, {table: 0 for table in NEW_TABLES})

    def test_failed_version_4_upgrade_rolls_back_and_can_retry(self):
        # 第四版失败时旧任务、版本记录和表结构一起回滚，修正后可重试。
        settings, task_id = self.seed_version_3()
        before = self.task_row(settings, task_id)
        sources = migration_sources()
        version, source, checksum = sources[3]
        broken = (version, source + "\nSELECT 1 / 0;", checksum)
        with patch(
            "agent_git_closure.db.migrate.migration_sources",
            return_value=sources[:3] + [broken],
        ):
            with self.assertRaises(psycopg.errors.DivisionByZero):
                migrate_database(settings)

        with IssueStore(settings).connect() as connection:
            versions = connection.execute(
                "SELECT version FROM agc_schema_migrations ORDER BY version"
            ).fetchall()
            columns = connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name='agc_tasks' "
                "AND column_name IN ('flow', 'config_snapshot', 'current_round')",
                (settings.database_schema,),
            ).fetchall()
            tables = connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname=%s AND tablename = ANY(%s)",
                (settings.database_schema, list(NEW_TABLES)),
            ).fetchall()
        self.assertEqual(versions, [{"version": 1}, {"version": 2}, {"version": 3}])
        self.assertEqual(columns, [])
        self.assertEqual(tables, [])
        self.assertEqual(self.task_row(settings, task_id), before)

        self.assertEqual(migrate_database(settings), [4])
        self.assertEqual(self.task_row(settings, task_id)["flow"], "baseline")


if __name__ == "__main__":
    unittest.main()
