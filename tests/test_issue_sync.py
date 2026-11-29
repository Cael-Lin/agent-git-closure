import hashlib
import hmac
import http.client
import io
import json
import threading
import unittest
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import psycopg
from pydantic import SecretStr

from agent_git_closure.app.cli import main
from agent_git_closure.app.settings import Settings
from agent_git_closure.db.connection import connect_database
from agent_git_closure.db.issue_store import IssueStore
from agent_git_closure.db.migrate import migrate_database, migration_sources
from agent_git_closure.integrations.github.client import GitHubClient, GitHubError
from agent_git_closure.integrations.github.models import Issue, Repository
from agent_git_closure.integrations.github.webhooks import create_webhook_server
from agent_git_closure.services.issue_sync import SyncWorker, sync_repository
from tests.support import PostgresTestCase, issue_payload


class IssuePagesTests(unittest.TestCase):
    def setUp(self):
        # 使用 API 替身，所有分页都不访问 GitHub。
        self.client = GitHubClient()
        self.repository = Repository(id=42, full_name="example/renamed")

    def test_state_all_and_pagination_preserve_closed_issues(self):
        # 按稳定 ID 拉取全部状态，并在满页后继续请求下一页。
        first = [issue_payload(number) for number in range(1, 101)]
        closed = issue_payload(101, state="closed")
        with patch.object(self.client, "_get", side_effect=[first, [closed]]) as request:
            pages = list(self.client.issue_pages(self.repository))
        self.assertEqual([len(page) for page in pages], [100, 1])
        self.assertEqual(pages[1][0].state, "closed")
        for index, call in enumerate(request.call_args_list, start=1):
            url = urlsplit(call.args[0])
            self.assertEqual(url.path, "/repositories/42/issues")
            self.assertEqual(
                parse_qs(url.query),
                {
                    "state": ["all"],
                    "sort": ["created"],
                    "direction": ["asc"],
                    "per_page": ["100"],
                    "page": [str(index)],
                },
            )

    def test_full_pull_request_page_does_not_end_scan(self):
        # 整页 PR 过滤后为空，仍继续读取后面的 issue。
        pull_requests = [{"pull_request": {}} for _ in range(100)]
        with patch.object(
            self.client, "_get", side_effect=[pull_requests, [issue_payload(101)]]
        ) as request:
            pages = list(self.client.issue_pages(self.repository))
        self.assertEqual([len(page) for page in pages], [0, 1])
        self.assertEqual(pages[1][0].number, 101)
        self.assertEqual(request.call_count, 2)

    def test_since_is_utc_and_naive_time_is_rejected_before_request(self):
        # 增量边界统一成 UTC，无时区时间不能进入请求。
        since = datetime(2026, 1, 2, 8, 30, 0, tzinfo=timezone(timedelta(hours=8)))
        with patch.object(self.client, "_get", return_value=[]) as request:
            self.assertEqual(list(self.client.issue_pages(self.repository, since)), [[]])
            query = parse_qs(urlsplit(request.call_args.args[0]).query)
            self.assertEqual(query["since"], ["2026-01-02T00:30:00+00:00"])
            request.reset_mock()
            with self.assertRaisesRegex(ValueError, "时区"):
                list(self.client.issue_pages(self.repository, since.replace(tzinfo=None)))
            request.assert_not_called()

    def test_invalid_page_is_rejected_instead_of_treated_as_empty(self):
        # API 格式错误必须使扫描失败，不能当作没有 issue。
        for payload in [{"message": "denied"}, [None]]:
            with (
                self.subTest(payload=payload),
                patch.object(self.client, "_get", return_value=payload),
                self.assertRaisesRegex(GitHubError, "列表格式无效"),
            ):
                list(self.client.issue_pages(self.repository))


class SyncTests(PostgresTestCase):
    def setUp(self):
        # 为同步测试准备真实隔离存储和可控 API。
        super().setUp()
        self.client = Mock(spec=GitHubClient)
        self.client.issue_pages.return_value = [[]]

    def set_cursor(self, repository, cursor):
        # 只在当前随机 schema 中设置已成功扫描的时间。
        self.store.request_sync(repository)
        with self.store.connect() as connection:
            connection.execute(
                "UPDATE agc_issue_sync_state SET sync_cursor=%s WHERE repository_id=%s",
                (cursor, repository.id),
            )

    def test_first_scan_is_full_even_after_newer_webhook(self):
        # 较新的 webhook 不能让首次全量跳过已有历史问题。
        recent = self.issue.model_copy(
            update={"updated_at": datetime(2026, 11, 1, tzinfo=UTC), "title": "较新回调"}
        )
        self.store.save_delivery(self.repository, recent, "recent")
        historical = Issue.model_validate(issue_payload(2))
        self.client.issue_pages.return_value = [[historical]]
        result = sync_repository(self.client, self.store, self.repository)
        self.client.issue_pages.assert_called_once_with(self.repository, None)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["fetched"], 1)
        self.assertEqual(self.count("agc_issues"), 2)
        self.assertIsNotNone(self.store.sync_state(self.repository).cursor)

    def test_each_repository_has_its_own_cursor_and_120_second_overlap(self):
        # 仓库各用自己的完整扫描进度，并向前重叠默认的 120 秒。
        first = datetime(2026, 1, 2, tzinfo=UTC)
        second = datetime(2026, 2, 3, tzinfo=UTC)
        other = Repository(id=2, full_name="example/other")
        self.assertEqual(self.settings.issue_sync_overlap_seconds, 120)
        self.set_cursor(self.repository, first)
        self.set_cursor(other, second)
        restarted = IssueStore(self.settings)
        sync_repository(self.client, restarted, self.repository)
        sync_repository(self.client, restarted, other)
        self.assertEqual(
            self.client.issue_pages.call_args_list[0].args,
            (self.repository, first - timedelta(seconds=120)),
        )
        self.assertEqual(
            self.client.issue_pages.call_args_list[1].args,
            (other, second - timedelta(seconds=120)),
        )

    def test_full_ignores_saved_cursor_and_keeps_monotonic_progress(self):
        # 强制全量不传时间下限，完成后仍保留独立进度。
        self.set_cursor(self.repository, datetime(2026, 1, 2, tzinfo=UTC))
        old = self.store.sync_state(self.repository).cursor
        result = sync_repository(self.client, self.store, self.repository, full=True)
        self.client.issue_pages.assert_called_once_with(self.repository, None)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(self.store.sync_state(self.repository).cursor, old)

    def test_page_failure_keeps_cursor_and_retry_is_idempotent(self):
        # 中间页失败保留已保存页和旧进度，重建存储后可安全重读。
        old = datetime(2026, 1, 2, tzinfo=UTC)
        self.set_cursor(self.repository, old)

        def interrupted_pages(repository, since):
            # 在第一页落库后模拟 API 中断。
            yield [self.issue]
            raise GitHubError("分页中断")

        self.client.issue_pages.side_effect = interrupted_pages
        with self.assertRaisesRegex(GitHubError, "分页中断"):
            sync_repository(self.client, self.store, self.repository)
        state = self.store.sync_state(self.repository)
        self.assertEqual(state.cursor, old)
        self.assertEqual((state.requested, state.completed), (1, 0))
        self.assertEqual(self.count("agc_issues"), 1)
        self.client.issue_pages.side_effect = None
        self.client.issue_pages.return_value = [
            [self.issue],
            [Issue.model_validate(issue_payload(2))],
        ]
        result = sync_repository(self.client, IssueStore(self.settings), self.repository)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["fetched"], result["changed"]), (2, 1))
        self.assertEqual(self.count("agc_issues"), 2)
        self.assertGreater(self.store.sync_state(self.repository).cursor, old)

    def test_empty_result_advances_to_scan_start_and_completes_requests(self):
        # 没有返回 issue 也算完整扫描，进度使用扫描开始时间。
        self.store.request_sync(self.repository)
        claimed = self.store.sync_state(self.repository)
        with patch.object(self.store, "sync_state", return_value=claimed):
            result = sync_repository(self.client, self.store, self.repository)
        state = self.store.sync_state(self.repository)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["fetched"], result["changed"]), (0, 0))
        self.assertEqual(state.cursor, claimed.started_at)
        self.assertEqual((state.requested, state.completed), (1, 1))

    def test_older_api_snapshot_does_not_replace_newer_webhook(self):
        # 补拉中遇到旧版本时保留回调已经保存的新快照。
        latest = self.issue.model_copy(
            update={
                "title": "已关闭",
                "state": "closed",
                "updated_at": self.issue.updated_at + timedelta(days=1),
            }
        )
        self.store.save_delivery(self.repository, latest, "latest")
        self.client.issue_pages.return_value = [[self.issue]]
        result = sync_repository(self.client, self.store, self.repository)
        self.assertEqual(result["changed"], 0)
        self.assertEqual(self.store.list_issues()[0]["issue"]["title"], "已关闭")
        self.assertEqual(self.store.list_issues()[0]["issue"]["state"], "closed")

    def test_scan_completion_keeps_new_requests_pending(self):
        # 扫描开始后的事件属于下一次扫描，不能被本次完成计数吞掉。
        self.store.request_sync(self.repository)

        def pages_with_event(repository, since):
            # 模拟分页期间另一个连接提交了新的 webhook。
            self.store.save_delivery(repository, self.issue, "during-scan")
            yield []

        self.client.issue_pages.side_effect = pages_with_event
        result = sync_repository(self.client, self.store, self.repository)
        state = self.store.sync_state(self.repository)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((state.requested, state.completed), (2, 1))
        self.client.issue_pages.side_effect = None
        sync_repository(self.client, self.store, self.repository, only_pending=True)
        state = self.store.sync_state(self.repository)
        self.assertEqual((state.requested, state.completed), (2, 2))

    def test_session_lock_excludes_other_connections_and_releases_on_error(self):
        # 相同仓库跨连接排他，异常退出后锁必须释放，其他仓库不受影响。
        other_store = IssueStore(self.settings)
        other = Repository(id=2, full_name="example/other")
        with self.assertRaisesRegex(RuntimeError, "扫描失败"):
            with self.store.sync_lock(self.repository) as acquired:
                self.assertTrue(acquired)
                with other_store.sync_lock(self.repository) as competing:
                    self.assertFalse(competing)
                with other_store.sync_lock(other) as independent:
                    self.assertTrue(independent)
                raise RuntimeError("扫描失败")
        with other_store.sync_lock(self.repository) as recovered:
            self.assertTrue(recovered)

    def test_busy_repository_does_not_call_api_or_advance_progress(self):
        # 已有扫描持锁时返回 busy，并保留待处理请求。
        self.store.request_sync(self.repository)
        with self.store.sync_lock(self.repository):
            result = sync_repository(self.client, IssueStore(self.settings), self.repository)
        self.assertEqual(result["status"], "busy")
        self.client.issue_pages.assert_not_called()
        state = self.store.sync_state(self.repository)
        self.assertIsNone(state.cursor)
        self.assertEqual(state.completed, 0)

    def test_cancel_after_api_returns_does_not_save_page_or_advance(self):
        # 请求返回时发生取消，当前页和扫描进度都不能当作完成。
        self.store.request_sync(self.repository)
        stop = threading.Event()

        def cancelled_pages(repository, since):
            # 在 API 返回第一页前模拟取消。
            stop.set()
            yield [self.issue]

        self.client.issue_pages.side_effect = cancelled_pages
        result = sync_repository(self.client, self.store, self.repository, stop=stop)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.count("agc_issues"), 0)
        state = self.store.sync_state(self.repository)
        self.assertIsNone(state.cursor)
        self.assertEqual(state.completed, 0)

    def test_no_pending_request_does_not_rescan(self):
        # 已完成请求的后台检查不重复访问 API。
        self.store.request_sync(self.repository)
        sync_repository(self.client, self.store, self.repository)
        self.client.reset_mock()
        result = sync_repository(self.client, self.store, self.repository, only_pending=True)
        self.assertEqual(result["status"], "idle")
        self.client.issue_pages.assert_not_called()

    def test_sync_request_failure_rolls_back_snapshot_and_delivery(self):
        # 请求登记失败必须连同快照与 delivery 回滚，相同投递仍能重试。
        self.store.save_delivery(self.repository, self.issue, "existing")
        newer = self.issue.model_copy(update={"title": "待提交"})
        with patch.object(self.store, "_request_sync", side_effect=psycopg.OperationalError):
            with self.assertRaises(psycopg.OperationalError):
                self.store.save_delivery(self.repository, newer, "retry")
        self.assertEqual(self.store.list_issues()[0]["issue"]["title"], self.issue.title)
        self.assertEqual(self.count("agc_deliveries"), 1)
        self.assertEqual(self.store.sync_state(self.repository).requested, 1)
        self.assertTrue(self.store.save_delivery(self.repository, newer, "retry"))
        self.assertEqual(self.store.sync_state(self.repository).requested, 2)


class MigrationTests(PostgresTestCase):
    def test_migrations_create_prefixed_tables_and_index(self):
        # 所有版本应用后，项目表与索引都带统一前缀。
        self.assertEqual([version for version, _, _ in migration_sources()], [1, 2, 3, 4])
        with self.store.connect() as connection:
            tables = connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname=%s",
                (self.settings.database_schema,),
            ).fetchall()
            indexes = connection.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname=%s",
                (self.settings.database_schema,),
            ).fetchall()
            versions = connection.execute(
                "SELECT version FROM agc_schema_migrations ORDER BY version"
            ).fetchall()
            foreign_key = connection.execute(
                "SELECT condeferrable, condeferred FROM pg_constraint "
                "WHERE conrelid='agc_deliveries'::regclass AND contype='f'"
            ).fetchone()
        self.assertEqual(
            {row["tablename"] for row in tables},
            {
                "agc_schema_migrations",
                "agc_repositories",
                "agc_issues",
                "agc_deliveries",
                "agc_issue_sync_state",
                "agc_tasks",
                "agc_task_rounds",
                "agc_agent_runs",
                "agc_task_checks",
            },
        )
        self.assertIn({"indexname": "agc_issues_updated_at_idx"}, indexes)
        self.assertTrue(all(row["indexname"].startswith("agc_") for row in indexes))
        self.assertEqual(
            versions,
            [{"version": 1}, {"version": 2}, {"version": 3}, {"version": 4}],
        )
        self.assertEqual(foreign_key, {"condeferrable": True, "condeferred": True})
        self.store.request_sync(self.repository)
        self.assertIsNone(self.store.sync_state(self.repository).cursor)

    def test_initial_migration_keeps_sync_counter_constraints(self):
        # 请求数和完成数不能为负，也不能把尚未请求的扫描记为完成。
        self.store.request_sync(self.repository)
        for assignment in ("requested=-1", "completed=-1", "completed=2"):
            with self.subTest(assignment=assignment):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    with self.store.connect() as connection:
                        connection.execute(f"UPDATE agc_issue_sync_state SET {assignment}")
        state = self.store.sync_state(self.repository)
        self.assertEqual((state.requested, state.completed), (1, 0))

    def test_failed_initial_migration_rolls_back_all_tables_and_can_retry(self):
        # 完整初始 SQL 出错时连同迁移记录回滚，修正后可重新初始化。
        settings = self.new_schema()
        version, source, _ = migration_sources()[0]
        broken = [(version, source + "\nINVALID SQL", "broken")]
        with patch("agent_git_closure.db.migrate.migration_sources", return_value=broken):
            with self.assertRaises(psycopg.errors.SyntaxError):
                migrate_database(settings)
        with connect_database(settings) as connection:
            tables = connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname=%s",
                (settings.database_schema,),
            ).fetchall()
        self.assertEqual(tables, [])
        self.assertEqual(migrate_database(settings), [1, 2, 3, 4])
        IssueStore(settings).check_ready()


class WorkerTests(PostgresTestCase):
    def start_worker(self, client, repositories=None):
        # 启动受控后台线程，并保证先关闭线程再清理数据库。
        worker = SyncWorker(client, self.store, repositories or [self.repository])
        worker.start()
        self.addCleanup(worker.close)
        return worker

    def test_startup_merges_existing_requests_into_one_scan(self):
        # 服务启动主动补拉，启动前堆积的请求在同一次扫描中完成。
        for _ in range(3):
            self.store.request_sync(self.repository)
        finished = threading.Event()
        original = self.store.finish_sync

        def finish(repository, state):
            # 完成真实事务后再通知测试线程读取。
            original(repository, state)
            finished.set()

        client = Mock(spec=GitHubClient)
        client.issue_pages.return_value = [[self.issue]]
        with patch.object(self.store, "finish_sync", side_effect=finish):
            worker = self.start_worker(client)
            self.assertTrue(finished.wait(5), "启动补拉未完成")
            worker.close()
        client.issue_pages.assert_called_once_with(self.repository, None)
        state = self.store.sync_state(self.repository)
        self.assertEqual((state.requested, state.completed), (4, 4))
        self.assertEqual(self.count("agc_issues"), 1)

    def test_webhook_ack_does_not_wait_for_api_and_new_requests_are_merged(self):
        # API 被阻塞时回调仍能确认提交，扫描期间的事件合并为下一次补拉。
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        calls = []
        original = self.store.finish_sync

        def pages(repository, since):
            # 第一轮 API 保持阻塞，直到 HTTP 回调已经返回。
            calls.append(threading.current_thread().name)
            if len(calls) == 1:
                entered.set()
                if not release.wait(5):
                    raise GitHubError("测试未释放 API")
            yield []

        def finish(repository, state):
            # 第二轮提交后让测试检查计数。
            original(repository, state)
            if state.requested == 3:
                finished.set()

        client = Mock(spec=GitHubClient)
        client.issue_pages.side_effect = pages
        with patch.object(self.store, "finish_sync", side_effect=finish):
            worker = self.start_worker(client)
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(5), "启动扫描没有进入 API")
            server = create_webhook_server(
                self.store, [self.repository], "test-secret", port=0, notify_sync=worker.notify
            )
            server_thread = threading.Thread(target=server.serve_forever)
            server_thread.start()
            try:
                for delivery in ["first", "second", "second"]:
                    body = json.dumps(
                        {
                            "action": "edited",
                            "repository": self.repository.model_dump(),
                            "issue": issue_payload(),
                        }
                    ).encode()
                    headers = {
                        "X-Hub-Signature-256": "sha256="
                        + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest(),
                        "X-GitHub-Event": "issues",
                        "X-GitHub-Delivery": delivery,
                    }
                    connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                    try:
                        connection.request("POST", "/webhooks/github", body=body, headers=headers)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 202)
                        response.read()
                    finally:
                        connection.close()
                self.assertEqual(calls, ["issue-sync"])
                self.assertEqual(self.store.sync_state(self.repository).requested, 3)
                release.set()
                self.assertTrue(finished.wait(5), "扫描期间的新事件没有触发下一轮")
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                server_thread.join(timeout=5)
                worker.close()
        self.assertEqual(calls, ["issue-sync", "issue-sync"])
        state = self.store.sync_state(self.repository)
        self.assertEqual((state.requested, state.completed), (3, 3))
        self.assertEqual(self.count("agc_deliveries"), 2)

    def test_failure_keeps_requests_and_other_repository_finishes_then_restart_recovers(self):
        # 一个仓库失败不阻止另一个仓库，重启后从持久请求继续补拉。
        other = Repository(id=2, full_name="example/other")
        healthy_finished = threading.Event()
        recovered = threading.Event()
        original = self.store.finish_sync
        client = Mock(spec=GitHubClient)

        def pages(repository, since):
            # 只有首仓库的 API 失败。
            if repository.id == 1:
                raise GitHubError("可重试故障")
            yield [Issue.model_validate(issue_payload(2))]

        def finish(repository, state):
            # 按仓库通知提交完成，避免依靠固定等待时间判断线程状态。
            original(repository, state)
            (recovered if repository.id == 1 else healthy_finished).set()

        client.issue_pages.side_effect = pages
        with (
            patch.object(self.store, "finish_sync", side_effect=finish),
            self.assertLogs("agent_git_closure.services.issue_sync", level="INFO") as errors,
        ):
            worker = self.start_worker(client, [self.repository, other])
            self.assertTrue(healthy_finished.wait(5), "其他仓库被失败阻塞")
            worker.close()
            failed = self.store.sync_state(self.repository)
            self.assertIsNone(failed.cursor)
            self.assertEqual((failed.requested, failed.completed), (1, 0))
            self.assertEqual(self.store.sync_state(other).completed, 1)
            self.assertEqual(client.issue_pages.call_count, 2)
            self.assertIn("可重试故障", "\n".join(errors.output))
            client.issue_pages.side_effect = None
            client.issue_pages.return_value = [[self.issue]]
            restarted = self.start_worker(client)
            self.assertTrue(recovered.wait(5), "重启后未恢复待处理请求")
            restarted.close()
        state = self.store.sync_state(self.repository)
        self.assertEqual((state.requested, state.completed), (2, 2))
        self.assertIsNotNone(state.cursor)
        self.assertEqual(self.count("agc_issues"), 2)


class SyncCliTests(PostgresTestCase):
    def test_manual_sync_without_model_or_webhook_secret_honors_full_and_repositories(self):
        # 手动同步不需要模型和 webhook 密钥，--repo 覆盖配置并支持 --full。
        self.store.request_sync(self.repository)
        sync_repository(Mock(issue_pages=Mock(return_value=[[]])), self.store, self.repository)
        settings = self.settings.model_copy(
            update={
                "github_webhook_secret": None,
                "openai_api_key": None,
                "github_repositories": ["ignored/project"],
            }
        )
        other = Repository(id=2, full_name="example/other")
        client = Mock(spec=GitHubClient)
        client.repository.side_effect = [self.repository, other]
        client.issue_pages.return_value = [[]]
        with (
            patch(
                "sys.argv",
                [
                    "agent-git-closure",
                    "issues",
                    "sync",
                    "--full",
                    "--repo",
                    self.repository.full_name,
                    "--repo",
                    other.full_name,
                ],
            ),
            patch("agent_git_closure.app.cli.Settings", wraps=Settings, return_value=settings),
            patch("agent_git_closure.integrations.github.client.GitHubClient", return_value=client),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            main()
        self.assertEqual(
            [call.args[0] for call in client.repository.call_args_list],
            [self.repository.full_name, other.full_name],
        )
        self.assertEqual([call.args[1] for call in client.issue_pages.call_args_list], [None, None])
        results = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([result["status"] for result in results], ["completed", "completed"])

    def test_multi_repository_failure_continues_and_exits_one_without_driver_secret(self):
        # 单仓库失败仍处理后续仓库，总退出码为 1，错误不暴露驱动凭据。
        other = Repository(id=2, full_name="example/other")
        client = Mock(spec=GitHubClient)
        client.repository.side_effect = [self.repository, other]
        client.issue_pages.side_effect = [
            psycopg.OperationalError("password=private-password"),
            [[]],
        ]
        with (
            patch(
                "sys.argv",
                [
                    "agent-git-closure",
                    "issues",
                    "sync",
                    "--repo",
                    self.repository.full_name,
                    "--repo",
                    other.full_name,
                ],
            ),
            patch("agent_git_closure.app.cli.Settings", wraps=Settings, return_value=self.settings),
            patch("agent_git_closure.integrations.github.client.GitHubClient", return_value=client),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 1)
        results = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([result["status"] for result in results], ["failed", "completed"])
        self.assertNotIn("private-password", output.getvalue())
        self.assertEqual(self.store.sync_state(self.repository).completed, 0)
        self.assertEqual(self.store.sync_state(other).completed, 1)

    def test_serve_starts_background_scan_and_closes_worker_on_interrupt(self):
        # serve 入口启动真实同步线程，并在 HTTP 服务中断时关闭线程。
        finished = threading.Event()
        original = self.store.finish_sync
        settings = self.settings.model_copy(
            update={"github_webhook_secret": SecretStr("test-secret")}
        )
        client = Mock(spec=GitHubClient)
        client.repository.return_value = self.repository
        client.issue_pages.return_value = [[self.issue]]
        server = Mock()
        server.__enter__ = Mock(return_value=server)
        server.__exit__ = Mock(return_value=False)

        def finish(repository, state):
            # 完成真实事务后允许模拟 HTTP 服务退出。
            original(repository, state)
            finished.set()

        def serve():
            # 通过完成事件等待后台扫描，不依靠固定 sleep。
            self.assertTrue(finished.wait(5), "serve 没有启动后台补拉")
            raise KeyboardInterrupt

        server.serve_forever.side_effect = serve
        with (
            patch(
                "sys.argv",
                ["agent-git-closure", "issues", "serve", "--repo", self.repository.full_name],
            ),
            patch("agent_git_closure.app.cli.Settings", wraps=Settings, return_value=settings),
            patch("agent_git_closure.integrations.github.client.GitHubClient", return_value=client),
            patch(
                "agent_git_closure.integrations.github.webhooks.create_webhook_server",
                return_value=server,
            ) as factory,
            patch("agent_git_closure.db.issue_store.IssueStore", return_value=self.store),
            patch.object(self.store, "finish_sync", side_effect=finish),
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 130)
        worker = factory.call_args.kwargs["notify_sync"].__self__
        self.assertFalse(worker.thread.is_alive())
        self.assertTrue(worker.stop.is_set())
        self.assertEqual(self.store.sync_state(self.repository).completed, 1)
        server.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
