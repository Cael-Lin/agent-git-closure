import unittest
from decimal import Decimal

from agent_git_closure.db.connection import DatabaseError
from agent_git_closure.db.run_store import RunStore
from agent_git_closure.db.task_store import TaskStore
from tests.support import PostgresTestCase


class RunStoreTests(PostgresTestCase):
    def setUp(self):
        # 准备 agent 任务和两个 issue 快照，后续测试直接写轮次与调用记录。
        super().setUp()
        self.store.save_issue_page(
            self.repository,
            [self.issue, self.issue.model_copy(update={"number": 2})],
        )
        self.tasks = TaskStore(self.settings)
        self.runs = RunStore(self.settings)
        self.task, _ = self.tasks.create("example/project", 1, "node:22", ["true"], 30)
        self.set_agent_flow(self.task.id)

    def set_agent_flow(self, task_id):
        # 把基线入口创建的任务切换成 agent 流程，保留原有外键关系。
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET flow='agent', config_snapshot='{"schema_version": 1}'::jsonb
                    WHERE id=%s""",
                (task_id,),
            )

    def task_used_cost(self, task_id):
        # 直接读取累计费用，任务结构暂未对外暴露这个字段。
        with self.tasks.connect() as connection:
            return connection.execute(
                "SELECT used_cost_usd FROM agc_tasks WHERE id=%s", (task_id,)
            ).fetchone()["used_cost_usd"]

    def test_start_round_numbers_rounds_and_updates_task(self):
        # 第一轮从任务基线开始，结束后下一轮沿用上一轮候选提交。
        first = self.runs.start_round(self.task.id, "initial", "a" * 40)
        self.assertEqual(first.round_number, 1)
        self.assertEqual(first.status, "coding")
        self.assertEqual(first.base_sha, "a" * 40)
        self.assertIsNone(first.candidate_sha)
        self.assertIsNone(first.finished_at)
        with self.tasks.connect() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT current_round FROM agc_tasks WHERE id=%s", (self.task.id,)
                ).fetchone()["current_round"],
                1,
            )
        self.assertEqual(self.runs.set_round_status(first.id, "testing").status, "testing")
        self.assertEqual(self.runs.set_round_status(first.id, "reviewing").status, "reviewing")
        finished = self.runs.finish_round(first.id, "succeeded", candidate_sha="b" * 40)
        self.assertEqual(finished.status, "succeeded")
        self.assertEqual(finished.candidate_sha, "b" * 40)
        self.assertIsNotNone(finished.finished_at)
        self.assertIsNone(self.runs.active_round(self.task.id))

        second = self.runs.start_round(self.task.id, "test_failed", "b" * 40)
        self.assertEqual(second.round_number, 2)
        self.assertEqual(
            [item.round_number for item in self.runs.list_rounds(self.task.id)],
            [1, 2],
        )
        self.assertEqual(self.runs.active_round(self.task.id).id, second.id)

    def test_second_active_round_is_rejected(self):
        # 同一任务同时只能有一个活动轮次，结束后才能开始下一轮。
        first = self.runs.start_round(self.task.id, "initial", "a" * 40)
        with self.assertRaisesRegex(DatabaseError, "已有活动轮次"):
            self.runs.start_round(self.task.id, "manual_retry", "a" * 40)
        self.runs.set_round_status(first.id, "testing")
        with self.assertRaisesRegex(DatabaseError, "已有活动轮次"):
            self.runs.start_round(self.task.id, "manual_retry", "a" * 40)
        self.runs.finish_round(first.id, "failed", error="测试失败")
        second = self.runs.start_round(self.task.id, "manual_retry", "a" * 40)
        self.assertEqual(second.round_number, 2)

    def test_finished_round_is_immutable(self):
        # 已结束的轮次不能再改状态，也不能重复结束。
        round_item = self.runs.start_round(self.task.id, "initial", "a" * 40)
        self.runs.finish_round(round_item.id, "succeeded", candidate_sha="b" * 40)
        with self.assertRaisesRegex(DatabaseError, "已结束"):
            self.runs.set_round_status(round_item.id, "testing")
        with self.assertRaisesRegex(DatabaseError, "已结束"):
            self.runs.finish_round(round_item.id, "failed")

    def test_record_candidate_advances_only_coding_round(self):
        # 记录候选提交和进入 testing 在同一个更新里完成，重复调用被拒绝。
        round_item = self.runs.start_round(self.task.id, "initial", "a" * 40)
        recorded = self.runs.record_candidate(round_item.id, "b" * 40)
        self.assertEqual(recorded.status, "testing")
        self.assertEqual(recorded.candidate_sha, "b" * 40)
        self.assertEqual(self.runs.active_round(self.task.id).id, round_item.id)
        with self.assertRaisesRegex(DatabaseError, "不在 coding 状态"):
            self.runs.record_candidate(round_item.id, "c" * 40)

    def test_agent_runs_track_attempts_usage_and_cost(self):
        # 同一角色只允许一个运行中的调用，费用在结束时累加到任务。
        run_item = self.runs.start_agent_run(
            self.task.id,
            "triage",
            1,
            "triage-model",
            provider="magpie",
            input_summary={"issue": 1},
        )
        self.assertIsNone(run_item.round_id)
        self.assertEqual(run_item.status, "running")
        with self.assertRaisesRegex(DatabaseError, "运行中的调用"):
            self.runs.start_agent_run(self.task.id, "triage", 2, "triage-model")
        self.assertEqual(self.runs.active_agent_run(self.task.id, "triage").id, run_item.id)

        finished = self.runs.finish_agent_run(
            run_item.id,
            "succeeded",
            result={"actionable": True},
            usage={"total_tokens": 10},
            cost_usd=Decimal("0.25"),
        )
        self.assertEqual(finished.status, "succeeded")
        self.assertEqual(finished.result, {"actionable": True})
        self.assertEqual(finished.usage, {"total_tokens": 10})
        self.assertEqual(finished.cost_usd, Decimal("0.250000"))
        self.assertIsNotNone(finished.finished_at)
        self.assertEqual(self.task_used_cost(self.task.id), Decimal("0.250000"))
        self.assertIsNone(self.runs.active_agent_run(self.task.id, "triage"))

        second = self.runs.start_agent_run(self.task.id, "triage", 2, "triage-model")
        self.runs.finish_agent_run(second.id, "invalid_output", error="结果格式错误")
        self.assertEqual(self.task_used_cost(self.task.id), Decimal("0.250000"))
        self.assertEqual(len(self.runs.list_agent_runs(self.task.id)), 2)

        with self.assertRaisesRegex(DatabaseError, "已结束"):
            self.runs.finish_agent_run(run_item.id, "failed")
        with self.assertRaisesRegex(ValueError, "不能为负数"):
            self.runs.finish_agent_run(second.id, "failed", cost_usd=Decimal("-1"))

    def test_agent_run_role_and_round_rules(self):
        # 判断调用不挂轮次，开发和评审必须挂轮次。
        with self.assertRaisesRegex(ValueError, "未知的角色"):
            self.runs.start_agent_run(self.task.id, "planner", 1, "model")
        with self.assertRaisesRegex(ValueError, "序号"):
            self.runs.start_agent_run(self.task.id, "triage", 0, "model")
        with self.assertRaisesRegex(ValueError, "模型名称"):
            self.runs.start_agent_run(self.task.id, "triage", 1, " ")
        with self.assertRaisesRegex(ValueError, "不关联轮次"):
            self.runs.start_agent_run(self.task.id, "triage", 1, "model", round_id=1)
        with self.assertRaisesRegex(ValueError, "必须关联轮次"):
            self.runs.start_agent_run(self.task.id, "development", 1, "model")
        round_item = self.runs.start_round(self.task.id, "initial", "a" * 40)
        development = self.runs.start_agent_run(
            self.task.id, "development", 1, "model", round_id=round_item.id
        )
        self.assertEqual(development.round_id, round_item.id)

    def test_agent_run_round_must_belong_to_task(self):
        # 不能把其他任务的轮次挂到当前任务的调用上。
        other, _ = self.tasks.create("example/project", 2, "node:22", ["true"], 30)
        self.set_agent_flow(other.id)
        other_round = self.runs.start_round(other.id, "initial", "c" * 40)
        with self.assertRaisesRegex(DatabaseError, "不存在"):
            self.runs.start_agent_run(
                self.task.id,
                "development",
                1,
                "model",
                round_id=other_round.id,
            )

    def test_check_evidence_scope_identity_and_round(self):
        # 基线检查不挂轮次，候选检查必须挂轮次，同序号不能重复记录。
        baseline = self.runs.record_check(
            self.task.id,
            "baseline",
            "install",
            1,
            ["echo", "ok"],
            "a" * 40,
            "logs/check-1.log",
        )
        self.assertIsNone(baseline.round_id)
        self.assertEqual(baseline.command, ["echo", "ok"])
        self.assertIsNone(baseline.exit_code)
        with self.assertRaisesRegex(DatabaseError, "已存在"):
            self.runs.record_check(
                self.task.id,
                "baseline",
                "install",
                1,
                ["echo", "ok"],
                "a" * 40,
                "logs/check-1.log",
            )
        with self.assertRaisesRegex(ValueError, "必须关联轮次"):
            self.runs.record_check(
                self.task.id,
                "candidate",
                "verify",
                1,
                ["true"],
                "b" * 40,
                "logs/check-2.log",
            )
        with self.assertRaisesRegex(ValueError, "不关联轮次"):
            self.runs.record_check(
                self.task.id,
                "baseline",
                "install",
                2,
                ["true"],
                "a" * 40,
                "logs/check-2.log",
                round_id=1,
            )

        round_item = self.runs.start_round(self.task.id, "initial", "a" * 40)
        candidate = self.runs.record_check(
            self.task.id,
            "candidate",
            "verify",
            1,
            ["uv", "run", "pytest"],
            "b" * 40,
            "logs/check-2.log",
            round_id=round_item.id,
            exit_code=0,
            started_at=baseline.started_at,
            finished_at=baseline.started_at,
        )
        self.assertEqual(candidate.round_id, round_item.id)
        self.assertEqual(candidate.exit_code, 0)
        self.assertEqual(
            [item.id for item in self.runs.list_checks(self.task.id)],
            [baseline.id, candidate.id],
        )
        self.assertEqual(
            [item.id for item in self.runs.list_checks(self.task.id, round_id=round_item.id)],
            [candidate.id],
        )

    def test_check_round_must_belong_to_task(self):
        # 候选检查引用其他任务的轮次时拒绝写入。
        other, _ = self.tasks.create("example/project", 2, "node:22", ["true"], 30)
        self.set_agent_flow(other.id)
        other_round = self.runs.start_round(other.id, "initial", "c" * 40)
        with self.assertRaisesRegex(DatabaseError, "不存在"):
            self.runs.record_check(
                self.task.id,
                "candidate",
                "verify",
                1,
                ["true"],
                "b" * 40,
                "logs/check-1.log",
                round_id=other_round.id,
            )


if __name__ == "__main__":
    unittest.main()
