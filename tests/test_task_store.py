import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg

from agent_git_closure.db.connection import DatabaseError
from agent_git_closure.db.task_store import TaskStore
from tests.support import PostgresTestCase


class TaskStoreTests(PostgresTestCase):
    def setUp(self):
        # 每个测试先写入仓库和 issue 快照，再使用独立的任务存储。
        super().setUp()
        self.tasks = TaskStore(self.settings)
        self.store.save_issue_page(self.repository, [self.issue])

    def create(self, issue_number=1, checks=None, image="node:22-bookworm", timeout=30):
        # 用固定配置创建任务，个别测试再覆盖字段。
        return self.tasks.create(
            "Example/Project",
            issue_number,
            image,
            checks or ["npm test"],
            timeout,
        )

    def create_agent(self, issue_number=1, config_snapshot=None, budget=None):
        # 创建带最小配置快照的 agent 任务。
        return self.tasks.create(
            "Example/Project",
            issue_number,
            "node:22",
            ["true"],
            30,
            flow="agent",
            config_snapshot=config_snapshot or {"schema_version": 1},
            budget=budget or {"max_rounds": 3},
        )

    def test_create_queues_task_with_frozen_config(self):
        # 创建后任务进入 queued，仓库名按不区分大小写解析。
        task, created = self.create(checks=["npm ci", "npm test"], timeout=120)
        self.assertTrue(created)
        self.assertEqual(task.status, "queued")
        self.assertEqual(task.repository, "example/project")
        self.assertEqual(task.issue_number, 1)
        self.assertEqual(task.issue_title, "问题 1")
        self.assertEqual(task.image, "node:22-bookworm")
        self.assertEqual(task.checks, ["npm ci", "npm test"])
        self.assertEqual(task.check_timeout_seconds, 120)
        self.assertIsNone(task.workspace)
        self.assertIsNone(task.base_sha)
        self.assertIsNone(task.lease_owner)

    def test_active_task_is_reused_without_overwriting_config(self):
        # 同一 issue 的活动任务只保留一条，重复创建不改变原配置。
        first, created = self.create()
        second, reused = self.create(checks=["echo other"], image="other:latest")
        self.assertTrue(created)
        self.assertFalse(reused)
        self.assertEqual(second.id, first.id)
        self.assertEqual(second.checks, ["npm test"])
        self.assertEqual(second.image, "node:22-bookworm")
        self.assertEqual(self.count("agc_tasks"), 1)

    def test_create_requires_synced_repository_and_issue(self):
        # 仓库或 issue 未同步时拒绝创建，不留下半条任务。
        with self.assertRaisesRegex(DatabaseError, "仓库 example/missing 尚未同步"):
            self.tasks.create("example/missing", 1, "node:22", ["true"], 30)
        with self.assertRaisesRegex(DatabaseError, "issue #99 尚未同步"):
            self.tasks.create("example/project", 99, "node:22", ["true"], 30)
        self.assertEqual(self.count("agc_tasks"), 0)

    def test_claim_sets_lease_and_rejects_second_executor(self):
        # 第一次领取成功，租约未过期时其他执行者不能抢占。
        task, _ = self.create()
        claimed = self.tasks.claim(task.id, "owner-a", 60)
        self.assertEqual(claimed.status, "running")
        self.assertEqual(claimed.lease_owner, "owner-a")
        self.assertIsNotNone(claimed.lease_expires_at)
        self.assertIsNotNone(claimed.started_at)
        with self.assertRaisesRegex(DatabaseError, "其他执行者"):
            self.tasks.claim(task.id, "owner-b", 60)
        self.assertEqual(self.tasks.get(task.id).lease_owner, "owner-a")

    def test_expired_lease_can_be_reclaimed_but_old_owner_cannot_finish(self):
        # 租约过期后允许重领，旧执行者不能再写结束状态。
        task, _ = self.create()
        self.tasks.claim(task.id, "owner-a", 60)
        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET lease_expires_at=%s WHERE id=%s",
                (datetime.now(UTC) - timedelta(minutes=1), task.id),
            )
        reclaimed = self.tasks.claim(task.id, "owner-b", 60)
        self.assertEqual(reclaimed.lease_owner, "owner-b")
        self.assertFalse(self.tasks.finish(task.id, "owner-a", "failed", "旧执行者"))
        self.assertEqual(self.tasks.get(task.id).status, "running")
        self.assertTrue(self.tasks.finish(task.id, "owner-b", "failed", "新执行者失败"))
        finished = self.tasks.get(task.id)
        self.assertEqual(finished.status, "failed")
        self.assertEqual(finished.error, "新执行者失败")
        self.assertIsNone(finished.lease_owner)
        self.assertIsNone(finished.lease_expires_at)

    def test_finished_task_cannot_be_claimed_but_can_be_recreated(self):
        # 结束后的任务不能重跑，同一 issue 可以创建新的任务记录。
        task, _ = self.create()
        self.tasks.claim(task.id, "owner", 60)
        self.tasks.finish(task.id, "owner", "succeeded")
        with self.assertRaisesRegex(DatabaseError, "已结束"):
            self.tasks.claim(task.id, "owner", 60)
        second, created = self.create()
        self.assertTrue(created)
        self.assertNotEqual(second.id, task.id)
        self.assertEqual(self.count("agc_tasks"), 2)

    def test_record_context_requires_current_lease(self):
        # 检出结果只能由当前执行者写入，租约失效时立即报错。
        task, _ = self.create()
        self.tasks.claim(task.id, "owner", 60)
        self.tasks.record_context(task.id, "owner", ".agc/tasks/1/repo", "main", "abc123")
        stored = self.tasks.get(task.id)
        self.assertEqual(stored.workspace, ".agc/tasks/1/repo")
        self.assertEqual(stored.base_branch, "main")
        self.assertEqual(stored.base_sha, "abc123")
        with self.assertRaisesRegex(DatabaseError, "租约已失效"):
            self.tasks.record_context(task.id, "other", ".agc/tasks/1/repo", "main", "abc")

    def test_list_returns_newest_tasks_first(self):
        # 列表按任务编号倒序，并带上仓库与 issue 标题。
        first, _ = self.create()
        self.store.save_issue_page(
            self.repository,
            [self.issue.model_copy(update={"number": 2, "title": "问题 2"})],
        )
        second, _ = self.create(issue_number=2)
        tasks = self.tasks.list(10)
        self.assertEqual([task.id for task in tasks], [second.id, first.id])
        self.assertEqual(tasks[0].issue_title, "问题 2")
        self.assertEqual(tasks[1].repository, "example/project")

    def test_active_unique_index_blocks_direct_duplicate(self):
        # 直接写库也必须经过活动任务唯一索引。
        task, _ = self.create()
        with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
            with self.tasks.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_tasks (
                           instance, repository_id, issue_number, status, image,
                           checks, check_timeout_seconds, created_at, updated_at
                       ) VALUES (%s, %s, %s, 'running', 'node:22', '["true"]', 30, now(), now())""",
                    (task.instance, task.repository_id, task.issue_number),
                )
        self.assertEqual(caught.exception.diag.constraint_name, "agc_tasks_active_identity_key")

    def test_agent_flow_statuses_keep_active_identity_and_terminal_status_releases(self):
        # 人工处理仍占用活动任务唯一键，终态释放后可以创建新任务。
        task, _ = self.create()
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET flow='agent', config_snapshot='{}'::jsonb, status='needs_human'
                    WHERE id=%s""",
                (task.id,),
            )
        reused, created = self.create()
        self.assertFalse(created)
        self.assertEqual(reused.id, task.id)
        self.assertEqual(self.count("agc_tasks"), 1)

        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET status='change_opened' WHERE id=%s", (task.id,)
            )
        second, created = self.create()
        self.assertTrue(created)
        self.assertNotEqual(second.id, task.id)
        self.assertEqual(self.count("agc_tasks"), 2)

    def test_create_agent_task_requires_snapshot_and_keeps_defaults(self):
        # agent 任务必须有配置快照；初始轮次和费用为 0，基线任务不能带这些配置。
        task, created = self.create_agent()
        self.assertTrue(created)
        self.assertEqual(task.flow, "agent")
        self.assertEqual(task.config_snapshot, {"schema_version": 1})
        self.assertEqual(task.budget, {"max_rounds": 3})
        self.assertEqual(task.current_round, 0)
        self.assertEqual(task.used_cost_usd, Decimal("0.000000"))
        self.assertIsNone(task.candidate_sha)
        self.assertIsNone(task.cancel_requested_at)

        with self.assertRaisesRegex(ValueError, "配置快照"):
            self.tasks.create("example/project", 2, "node:22", ["true"], 30, flow="agent")
        with self.assertRaisesRegex(ValueError, "不使用配置快照"):
            self.tasks.create(
                "example/project",
                2,
                "node:22",
                ["true"],
                30,
                config_snapshot={"schema_version": 1},
            )
        with self.assertRaisesRegex(ValueError, "不使用预算快照"):
            self.tasks.create(
                "example/project", 2, "node:22", ["true"], 30, budget={"max_rounds": 3}
            )
        with self.assertRaisesRegex(ValueError, "未知的任务流程"):
            self.tasks.create("example/project", 2, "node:22", ["true"], 30, flow="other")

    def test_agent_claim_moves_queued_task_to_triaging_and_recovers_stage(self):
        # 首次领取进入 triaging；租约过期后按中断时的阶段恢复。
        task, _ = self.create_agent()
        claimed = self.tasks.claim(task.id, "owner-a", 60)
        self.assertEqual(claimed.status, "triaging")
        self.assertEqual(claimed.lease_owner, "owner-a")
        self.assertIsNotNone(claimed.started_at)
        with self.assertRaisesRegex(DatabaseError, "其他执行者"):
            self.tasks.claim(task.id, "owner-b", 60)

        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks SET status='coding', lease_expires_at=%s
                    WHERE id=%s""",
                (datetime.now(UTC) - timedelta(minutes=1), task.id),
            )
        recovered = self.tasks.claim(task.id, "owner-b", 60)
        self.assertEqual(recovered.status, "coding")
        self.assertEqual(recovered.lease_owner, "owner-b")

    def test_needs_human_requires_resume_and_keeps_progress(self):
        # 人工处理会释放租约并阻止自动领取，恢复后保留轮次和累计费用。
        task, _ = self.create_agent()
        self.tasks.claim(task.id, "owner", 60)
        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET current_round=2, used_cost_usd=0.5 WHERE id=%s",
                (task.id,),
            )
        paused = self.tasks.set_status(task.id, "owner", "needs_human", error="缺少复现步骤")
        self.assertEqual(paused.status, "needs_human")
        self.assertEqual(paused.error, "缺少复现步骤")
        self.assertIsNone(paused.lease_owner)
        with self.assertRaisesRegex(DatabaseError, "tasks resume"):
            self.tasks.claim(task.id, "owner-b", 60)

        resumed = self.tasks.resume(task.id)
        self.assertEqual(resumed.status, "queued")
        self.assertEqual(resumed.current_round, 2)
        self.assertEqual(resumed.used_cost_usd, Decimal("0.500000"))
        claimed = self.tasks.claim(task.id, "owner-b", 60)
        self.assertEqual(claimed.status, "triaging")
        self.assertIsNone(claimed.error)

    def test_set_status_enforces_lease_and_terminal_rules(self):
        # 只有持有租约的执行者能推进状态，终态会释放租约且不能改写。
        task, _ = self.create_agent()
        self.tasks.claim(task.id, "owner", 60)
        with self.assertRaisesRegex(DatabaseError, "租约已失效"):
            self.tasks.set_status(task.id, "other", "coding")
        with self.assertRaises(ValueError):
            self.tasks.set_status(task.id, "owner", "queued")

        finished = self.tasks.set_status(
            task.id,
            "owner",
            "succeeded",
            candidate_sha="c" * 40,
            report_path="/tmp/tasks/1/report.json",
        )
        self.assertEqual(finished.status, "succeeded")
        self.assertEqual(finished.candidate_sha, "c" * 40)
        self.assertEqual(finished.report_path, "/tmp/tasks/1/report.json")
        self.assertIsNotNone(finished.finished_at)
        self.assertIsNone(finished.lease_owner)
        with self.assertRaisesRegex(DatabaseError, "已结束"):
            self.tasks.set_status(task.id, "owner", "coding")
        with self.assertRaisesRegex(DatabaseError, "只有 needs_human"):
            self.tasks.resume(task.id)

    def test_cancel_queued_agent_task(self):
        # 排队中的 agent 任务直接取消，终态不能再取消。
        task, _ = self.create_agent()
        cancelled = self.tasks.cancel(task.id)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNotNone(cancelled.cancel_requested_at)
        self.assertIsNotNone(cancelled.finished_at)
        self.assertIsNone(cancelled.lease_owner)
        with self.assertRaisesRegex(DatabaseError, "已结束"):
            self.tasks.cancel(task.id)

    def test_cancel_active_agent_task_only_sets_flag(self):
        # 运行中的 agent 任务只写取消标记，由执行者在阶段边界收尾。
        task, _ = self.create_agent()
        self.tasks.claim(task.id, "owner", 60)
        flagged = self.tasks.cancel(task.id)
        self.assertEqual(flagged.status, "triaging")
        self.assertIsNotNone(flagged.cancel_requested_at)
        self.assertEqual(flagged.lease_owner, "owner")
        with self.assertRaisesRegex(DatabaseError, "已请求取消"):
            self.tasks.set_status(task.id, "owner", "coding")
        finished = self.tasks.set_status(task.id, "owner", "cancelled")
        self.assertEqual(finished.status, "cancelled")
        self.assertIsNone(finished.lease_owner)
        self.assertIsNotNone(finished.cancel_requested_at)

    def test_cancel_baseline_task_queued_only(self):
        # 排队中的基线任务可以取消；运行中的基线任务交给进程信号处理。
        queued, _ = self.create()
        self.assertEqual(self.tasks.cancel(queued.id).status, "cancelled")

        running, _ = self.create()
        self.tasks.claim(running.id, "owner", 60)
        with self.assertRaisesRegex(DatabaseError, "运行中的基线任务"):
            self.tasks.cancel(running.id)

    def test_check_constraints_reject_invalid_configuration(self):
        # 状态、镜像、检查数组、超时和 issue 编号都有数据库层约束。
        task, _ = self.create()
        for assignment in (
            "status='unknown'",
            "image=''",
            "checks='[]'::jsonb",
            "check_timeout_seconds=0",
            "issue_number=0",
        ):
            with self.subTest(assignment=assignment):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    with self.tasks.connect() as connection:
                        connection.execute(f"UPDATE agc_tasks SET {assignment}")

    def test_foreign_key_blocks_task_for_missing_issue(self):
        # 任务只能引用已存在的 issue 快照。
        with self.assertRaises(psycopg.errors.ForeignKeyViolation) as caught:
            with self.tasks.connect() as connection:
                connection.execute(
                    """INSERT INTO agc_tasks (
                           instance, repository_id, issue_number, status, image,
                           checks, check_timeout_seconds, created_at, updated_at
                       ) VALUES (%s, 1, 99, 'queued', 'node:22', '["true"]', 30, now(), now())""",
                    ("https://github.com",),
                )
        self.assertEqual(caught.exception.diag.constraint_name, "agc_tasks_issue_fkey")


if __name__ == "__main__":
    unittest.main()
