import hashlib
import hmac
import http.client
import io
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

import psycopg
from psycopg import sql
from pydantic import ValidationError

from agent_git_closure.cli import main
from agent_git_closure.config import Settings
from agent_git_closure.database import DatabaseError, connect_database, migrate_database
from agent_git_closure.github import GitHubClient, GitHubError, Issue, Repository
from agent_git_closure.issue_ingestion import create_webhook_server
from agent_git_closure.issue_store import INSTANCE, IssueStore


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


class GitHubClientTests(unittest.TestCase):
    def test_http_errors_hide_response_and_credentials(self):
        # 平台错误不向终端暴露认证信息。
        client = GitHubClient(token="private-token")
        error = HTTPError("https://api.github.com", 429, "private-token", {}, None)
        with patch("agent_git_closure.github.urlopen", side_effect=error):
            with self.assertRaises(GitHubError) as caught:
                client.repository("example/project")
        self.assertIn("429", str(caught.exception))
        self.assertNotIn("private-token", str(caught.exception))

    def test_interrupted_http_response_is_reported_as_network_failure(self):
        # 响应读取中断应当明确报网络错误。
        with patch(
            "agent_git_closure.github.urlopen", side_effect=http.client.IncompleteRead(b"partial")
        ):
            with self.assertRaisesRegex(GitHubError, "网络请求失败"):
                GitHubClient().repository("example/project")

    def test_invalid_timeout_and_database_configuration_is_rejected(self):
        # 超时、端口和 schema 无效时不创建数据库连接。
        for field, value in [
            ("github_timeout_seconds", float("inf")),
            ("issue_sync_overlap_seconds", 0),
            ("database_port", 0),
            ("database_connect_timeout_seconds", 0),
            ("database_statement_timeout_ms", 0),
            ("database_lock_timeout_ms", 0),
            ("database_schema", "public,other"),
        ]:
            with self.subTest(field=field), self.assertRaises(ValidationError):
                Settings(_env_file=None, **{field: value})

    def test_malformed_repository_environment_reports_usage_error(self):
        # 错误的仓库配置只输出用法提示。
        with (
            patch.dict(os.environ, {"AGC_GITHUB_REPOSITORIES": "not-json"}),
            patch("sys.argv", ["agent-git-closure", "issues", "serve"]),
            patch("sys.stderr", new_callable=io.StringIO) as error,
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("JSON 数组", error.getvalue())
        self.assertNotIn("not-json", error.getvalue())

    def test_repository_config_validation(self):
        # 仓库路径校验和忽略大小写去重保持有效。
        settings = Settings(
            _env_file=None,
            github_repositories=["example/project", "EXAMPLE/project"],
        )
        self.assertEqual(settings.github_repositories, ["example/project"])
        for name in ["https://github.com/example/project", "owner/..", "owner/repo?token=secret"]:
            with self.subTest(name=name), self.assertRaises(ValidationError):
                Settings(_env_file=None, github_repositories=[name])

    def test_poll_command_is_removed(self):
        # 旧轮询命令不能继续启动后台拉取。
        with (
            patch("sys.argv", ["agent-git-closure", "issues", "poll"]),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 2)

    def test_sqlite_import_command_is_removed(self):
        # 旧导入命令在参数解析时直接拒绝。
        with (
            patch("sys.argv", ["agent-git-closure", "db", "import-sqlite", "legacy.sqlite3"]),
            patch("sys.stderr", new_callable=io.StringIO),
            patch("agent_git_closure.cli.Settings") as settings,
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 2)
        settings.assert_not_called()

    def test_database_error_output_hides_driver_credentials(self):
        # 驱动异常中的连接串不进入 CLI 错误输出。
        with (
            patch("sys.argv", ["agent-git-closure", "db", "migrate"]),
            patch(
                "agent_git_closure.database.migrate_database",
                side_effect=psycopg.OperationalError("password=private-password"),
            ),
            patch("sys.stderr", new_callable=io.StringIO) as error,
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("OperationalError", error.getvalue())
        self.assertNotIn("private-password", error.getvalue())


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


class StoreTests(PostgresTestCase):
    def test_delivery_deduplication_survives_restart(self):
        # 重建存储对象后仍按持久化 delivery 去重，且不增加请求。
        self.assertTrue(self.store.save_delivery(self.repository, self.issue, "delivery-1"))
        restarted = IssueStore(self.settings)
        self.assertFalse(restarted.save_delivery(self.repository, self.issue, "delivery-1"))
        self.assertEqual(len(restarted.list_issues()), 1)
        self.assertEqual(restarted.sync_state(self.repository).requested, 1)

    def test_same_number_in_different_repositories_is_independent(self):
        # 不同仓库的同号 issue 分别保存。
        self.store.save_delivery(self.repository, self.issue, "first")
        self.store.save_delivery(Repository(id=2, full_name="example/other"), self.issue, "second")
        self.assertEqual(len(self.store.list_issues()), 2)

    def test_stale_delivery_cannot_overwrite_latest_snapshot(self):
        # 乱序投递不会覆盖更新时间更晚的快照。
        latest = self.issue.model_copy(
            update={"title": "已更新", "updated_at": self.issue.updated_at + timedelta(seconds=1)}
        )
        self.store.save_delivery(self.repository, latest, "latest")
        self.store.save_delivery(self.repository, self.issue, "stale")
        self.assertEqual(self.store.list_issues()[0]["issue"]["title"], "已更新")

    def test_renamed_repository_keeps_stable_identity(self):
        # 仓库改名不产生第二份问题身份。
        self.store.save_delivery(self.repository, self.issue, "first")
        renamed = Repository(id=1, full_name="example/renamed")
        self.store.save_delivery(renamed, self.issue, "second")
        self.assertEqual(self.count("agc_issues"), 1)
        self.assertEqual(self.store.list_issues()[0]["repository"], "example/renamed")

    def test_delivery_failure_rolls_back_all_records(self):
        # 写快照失败时仓库、投递和同步请求一起回滚。
        with patch.object(self.store, "_issue", side_effect=psycopg.OperationalError):
            with self.assertRaises(psycopg.OperationalError):
                self.store.save_delivery(self.repository, self.issue, "retry")
        for table in ["agc_repositories", "agc_issues", "agc_deliveries", "agc_issue_sync_state"]:
            self.assertEqual(self.count(table), 0)
        self.assertTrue(self.store.save_delivery(self.repository, self.issue, "retry"))

    def test_deferred_constraint_failure_is_not_acknowledged(self):
        # 提交时才发生的外键错误也不能记录投递成功或同步请求。
        with patch.object(self.store, "_issue", return_value=0):
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                self.store.save_delivery(self.repository, self.issue, "retry")
        self.assertEqual(self.count("agc_deliveries"), 0)
        self.assertEqual(self.count("agc_issue_sync_state"), 0)
        self.assertTrue(self.store.save_delivery(self.repository, self.issue, "retry"))

    def test_connection_is_closed_when_commit_fails(self):
        # 延迟外键在提交时失败，也必须释放真实连接。
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.store.connect() as connection:
                connection.execute(
                    "INSERT INTO agc_deliveries "
                    "(instance, delivery_id, repository_id, issue_number) "
                    "VALUES (%s, %s, %s, %s)",
                    (INSTANCE, "missing-issue", 1, 1),
                )
        self.assertTrue(connection.closed)
        self.assertEqual(self.count("agc_deliveries"), 0)

    def test_concurrent_duplicate_delivery_has_one_winner(self):
        # 多个真实连接同时投递只提交一份去重记录、快照和请求。
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(
                executor.map(
                    lambda _: self.store.save_delivery(self.repository, self.issue, "same"),
                    range(6),
                )
            )
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.count("agc_deliveries"), 1)
        self.assertEqual(self.count("agc_issues"), 1)
        self.assertEqual(self.store.sync_state(self.repository).requested, 1)

    def test_delivery_identity_collision_rolls_back(self):
        # 同一投递 ID 不能悄悄指向另一个问题。
        self.store.save_delivery(self.repository, self.issue, "same")
        another = Issue.model_validate(issue_payload(2))
        with self.assertRaises(DatabaseError):
            self.store.save_delivery(self.repository, another, "same")
        self.assertEqual(self.count("agc_issues"), 1)
        self.assertEqual(self.store.sync_state(self.repository).requested, 1)

    def test_migration_is_idempotent_and_checks_checksum(self):
        # 重复迁移不改已有快照，SQL 校验值不符时拒绝继续。
        self.store.save_delivery(self.repository, self.issue, "first")
        self.assertEqual(migrate_database(self.settings), [])
        self.assertEqual(self.count("agc_issues"), 1)
        with self.store.connect() as connection:
            connection.execute("UPDATE agc_schema_migrations SET checksum='invalid'")
        with self.assertRaises(DatabaseError):
            migrate_database(self.settings)

    def test_concurrent_migrations_apply_version_once(self):
        # 多个连接同时升级时，版本 SQL 只执行一次。
        settings = self.new_schema()
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(migrate_database, [settings] * 4))
        self.assertEqual(sum(result == [1, 2] for result in results), 1)
        self.assertEqual(sum(result == [] for result in results), 3)
        IssueStore(settings).check_ready()

    def test_unmigrated_schema_is_not_initialized_by_store(self):
        # 普通存储启动不能隐式建表。
        settings = self.new_schema()
        with self.assertRaisesRegex(DatabaseError, "db migrate"):
            IssueStore(settings).check_ready()
        with connect_database(settings) as connection:
            rows = connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname=%s",
                (settings.database_schema,),
            ).fetchall()
        self.assertEqual(rows, [])

    def test_failed_migration_rolls_back_schema_and_version(self):
        # 版本 SQL 失败后不留下表或成功版本记录。
        settings = self.new_schema()
        with patch(
            "agent_git_closure.database.migration_sources",
            return_value=[(1, "CREATE TABLE partial (id INT); INVALID SQL", "bad")],
        ):
            with self.assertRaises(psycopg.errors.SyntaxError):
                migrate_database(settings)
        self.assertEqual(migrate_database(settings), [1, 2])
        with connect_database(settings) as connection:
            self.assertIsNone(
                connection.execute("SELECT to_regclass('partial') AS name").fetchone()["name"]
            )

    def test_list_limit_and_timestamptz_storage(self):
        # 列表限制数量，数据库使用带时区时间与 JSONB。
        self.store.save_delivery(self.repository, self.issue, "one")
        self.store.save_delivery(self.repository, Issue.model_validate(issue_payload(2)), "two")
        self.assertEqual(len(self.store.list_issues(1)), 1)
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT pg_typeof(updated_at)::text AS time_type, "
                "pg_typeof(snapshot)::text AS json_type FROM agc_issues LIMIT 1"
            ).fetchone()
        self.assertEqual(row, {"time_type": "timestamp with time zone", "json_type": "jsonb"})


class WebhookTests(PostgresTestCase):
    def setUp(self):
        # 为真实数据库启动临时本地 HTTP 接收器。
        super().setUp()
        self.server = create_webhook_server(self.store, [self.repository], "test-secret", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.payload = {
            "action": "opened",
            "repository": self.repository.model_dump(),
            "issue": issue_payload(),
        }

    def stop_server(self):
        # 先停 HTTP 线程，再释放数据库隔离 schema。
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(self, payload=None, *, event="issues", signature=None, delivery="delivery-1"):
        # 发送签名模拟事件并读取 HTTP 状态。
        body = json.dumps(self.payload if payload is None else payload).encode()
        digest = "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": digest if signature is None else signature,
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
        }
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request("POST", "/webhooks/github", body=body, headers=headers)
            response = connection.getresponse()
            result = response.status
            response.read()
            return result
        finally:
            connection.close()

    def test_opened_issue_is_saved_before_ack_and_repeated_delivery_is_deduplicated(self):
        # 成功响应时另一条连接已能看到快照和请求，重复投递不新增。
        with self.assertLogs("agent_git_closure.issue_ingestion", level="INFO") as logs:
            self.assertEqual(self.post(), 202)
            self.assertEqual(self.post(), 202)
        text = "\n".join(logs.output)
        self.assertIn("HTTP=202 结果=已保存", text)
        self.assertIn("HTTP=202 结果=已接收过此事件", text)
        self.assertIn("仓库=example/project issue=#1 action=opened", text)
        self.assertNotIn("复现说明", text)
        self.assertEqual(len(self.store.list_issues()), 1)
        self.assertEqual(self.store.list_issues()[0]["issue"]["title"], "问题 1")
        self.assertEqual(self.store.sync_state(self.repository).requested, 1)

    def test_invalid_signature_rejected(self):
        # 签名不符时不写库。
        self.assertEqual(self.post(signature="sha256=" + "0" * 64), 401)
        self.assertEqual(self.post(signature=""), 401)
        self.assertEqual(self.store.list_issues(), [])

    def test_unregistered_repository_rejected(self):
        # 不接收未登记仓库事件。
        self.payload["repository"]["id"] = 2
        self.assertEqual(self.post(), 403)
        self.assertEqual(self.store.list_issues(), [])

    def test_supported_actions_update_snapshot_and_ignore_unknown_actions(self):
        # 订阅的四种 action 保存快照，其他 action 不写入或触发请求。
        for index, action in enumerate(["opened", "edited", "closed", "reopened"], start=1):
            self.payload["action"] = action
            self.payload["issue"]["title"] = action
            self.payload["issue"]["state"] = "closed" if action == "closed" else "open"
            with self.subTest(action=action):
                self.assertEqual(self.post(delivery=action), 202)
                self.assertEqual(self.store.list_issues()[0]["issue"]["title"], action)
                self.assertEqual(self.store.sync_state(self.repository).requested, index)
        self.payload["action"] = "labeled"
        self.assertEqual(self.post(delivery="ignored"), 200)
        self.assertEqual(self.store.sync_state(self.repository).requested, 4)
        self.assertEqual(self.count("agc_deliveries"), 4)

    def test_ping_and_pr_are_ignored(self):
        # 保持 ping 协议并过滤 PR。
        self.assertEqual(self.post(event="ping"), 200)
        self.assertEqual(self.post(event="pull_request"), 200)
        self.payload["issue"]["pull_request"] = {}
        self.assertEqual(self.post(), 200)
        self.assertEqual(self.store.list_issues(), [])
        self.assertEqual(self.count("agc_issue_sync_state"), 0)

    def test_missing_delivery_and_malformed_payload_are_rejected(self):
        # 缺少投递 ID 或正文无效时返回参数错误。
        self.assertEqual(self.post(delivery=""), 400)
        self.assertEqual(self.post(payload=[]), 400)
        self.payload["issue"]["updated_at"] = "invalid"
        self.assertEqual(self.post(), 400)

    def test_storage_failure_returns_503_and_allows_redelivery(self):
        # 持久化错误返回 503，恢复后相同 delivery 可以成功。
        with (
            patch.object(self.store, "_issue", side_effect=psycopg.OperationalError("db-private")),
            self.assertLogs("agent_git_closure.issue_ingestion", level="INFO") as logs,
        ):
            self.assertEqual(self.post(), 503)
        text = "\n".join(logs.output)
        self.assertIn("OperationalError", text)
        self.assertIn("HTTP=503", text)
        self.assertNotIn("db-private", text)
        self.assertNotIn("结果=已保存", text)
        self.assertEqual(self.post(), 202)
        self.assertEqual(len(self.store.list_issues()), 1)

    def test_commit_failure_returns_503_and_allows_redelivery(self):
        # 提交时的延迟外键错误不会被误报为接收成功。
        with patch.object(self.store, "_issue", return_value=0):
            self.assertEqual(self.post(), 503)
        self.assertEqual(self.post(), 202)


if __name__ == "__main__":
    unittest.main()
