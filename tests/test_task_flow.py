import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_git_closure.agents.triage import TriageCall
from agent_git_closure.db.run_store import RunStore
from agent_git_closure.db.task_store import TaskStore
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.services.task_flow import run_agent_task
from tests.support import PostgresTestCase


def triage_payload(**overrides):
    # 构造判断 Agent 的正常结果，测试按需覆盖单个字段。
    return {
        "actionable": True,
        "problem_type": "bug",
        "missing_info": [],
        "acceptance_criteria": ["回归用例通过"],
        "reproduction_steps": ["运行回归用例"],
        "expected_scope": ["src/example.py"],
        "confidence": 0.9,
        "reason": "可以复现并修复",
        **overrides,
    }


class AgentTaskFlowTests(PostgresTestCase):
    def setUp(self):
        # 准备一个 agent 任务，判断配置固定为 2 次尝试。
        super().setUp()
        self.settings = self.settings.model_copy(
            update={"triage_base_url": "http://127.0.0.1:3425/v1"}
        )
        self.store.save_issue_page(self.repository, [self.issue])
        self.tasks = TaskStore(self.settings)
        self.runs = RunStore(self.settings)
        self.task, _ = self.tasks.create(
            "example/project",
            1,
            "node:22",
            ["true"],
            30,
            flow="agent",
            config_snapshot={
                "schema_version": 1,
                "triage": {
                    "provider": "magpie",
                    "model": "triage-model",
                    "timeout_seconds": 5,
                    "max_attempts": 2,
                },
            },
            budget={"max_cost_usd": 1, "max_seconds": 600},
        )

    def run_flow(self, outcomes):
        # 用固定结果序列代替模型调用，返回结果、报告和原始提示词。
        prompts = []
        queue = list(outcomes)

        def caller(prompt):
            prompts.append(prompt)
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            content = item if isinstance(item, str) else json.dumps(item)
            return TriageCall(
                content=content,
                usage={"total_tokens": 10},
                cost_usd=Decimal("0.01"),
            )

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = run_agent_task(
                self.settings,
                self.task.id,
                workspace_root=root,
                triage_caller=caller,
            )
            report_path = root / "tasks" / str(self.task.id) / "report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertFalse((root / "tasks" / str(self.task.id) / "repo").exists())
        return result, report, prompts

    def task_status(self):
        # 读取最新任务状态，避免使用领取前的旧对象。
        return self.tasks.get(self.task.id)

    def test_missing_info_goes_to_human_without_workspace(self):
        # 信息不足时停在 needs_human，不创建容器或工作区。
        result, report, prompts = self.run_flow(
            [triage_payload(actionable=False, missing_info=["运行日志"], reason="信息不足")]
        )
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("运行日志", task.error)
        self.assertEqual(result["task"]["status"], "needs_human")
        self.assertEqual(report["status"], "needs_human")
        self.assertEqual(report["attempts"][0]["outcome"], "needs_human")
        self.assertIsNone(task.workspace)
        self.assertTrue(task.report_path.endswith("report.json"))
        self.assertEqual(len(prompts), 1)
        self.assertIn("<<<ISSUE_BODY_START>>>", prompts[0])
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["succeeded"])
        self.assertEqual(task.used_cost_usd, Decimal("0.010000"))

    def test_incomplete_result_retries_then_goes_to_human(self):
        # 故障类问题两次都没有复现步骤，重试后转人工并保留两次费用。
        result, report, prompts = self.run_flow(
            [triage_payload(reproduction_steps=[]), triage_payload(reproduction_steps=[])]
        )
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("已尝试 2 次", task.error)
        self.assertIn("复现步骤", task.error)
        self.assertEqual(len(prompts), 2)
        self.assertEqual(
            [attempt["outcome"] for attempt in report["attempts"]], ["incomplete", "incomplete"]
        )
        self.assertEqual(task.used_cost_usd, Decimal("0.020000"))
        self.assertEqual(result["report"]["status"], "needs_human")

    def test_invalid_json_retries_and_records_invalid_output(self):
        # 无法解析的结果按 invalid_output 记录，达到上限后转人工。
        result, report, prompts = self.run_flow(["不是 JSON", "仍然不是 JSON"])
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("已尝试 2 次", task.error)
        self.assertEqual(len(prompts), 2)
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["invalid_output", "invalid_output"])
        self.assertEqual(task.used_cost_usd, Decimal("0.020000"))
        self.assertEqual([item["status"] for item in report["attempts"]], ["invalid_output"] * 2)

    def test_pass_moves_to_preparing_and_keeps_triage_result(self):
        # 判断通过后进入 preparing，报告说明后续阶段尚未实现。
        result, report, _ = self.run_flow([triage_payload()])
        task = self.task_status()
        self.assertEqual(task.status, "preparing")
        self.assertIsNone(task.error)
        self.assertIsNone(task.candidate_sha)
        self.assertEqual(task.current_round, 0)
        self.assertEqual(report["status"], "preparing")
        self.assertIn("尚未实现", report["note"])
        self.assertTrue(report["triage"]["actionable"])
        self.assertEqual(result["task"]["status"], "preparing")
        self.assertEqual(task.used_cost_usd, Decimal("0.010000"))

    def test_cancel_during_call_wins_at_stage_boundary(self):
        # 模型调用期间写入取消标记，结束后转 cancelled 而不是继续准备。
        def caller(prompt):
            self.tasks.cancel(self.task.id)
            return TriageCall(
                content=json.dumps(triage_payload()),
                usage={"total_tokens": 10},
                cost_usd=Decimal("0.01"),
            )

        with TemporaryDirectory() as tmp:
            result = run_agent_task(
                self.settings,
                self.task.id,
                workspace_root=Path(tmp),
                triage_caller=caller,
            )
        task = self.task_status()
        self.assertEqual(task.status, "cancelled")
        self.assertIsNotNone(task.cancel_requested_at)
        self.assertEqual(result["report"]["status"], "cancelled")
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["succeeded"])

    def test_budget_exhausted_skips_model_call(self):
        # 费用已经达到上限时不再调用模型，直接转人工。
        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET budget='{\"max_cost_usd\": 0}'::jsonb WHERE id=%s",
                (self.task.id,),
            )
        with TemporaryDirectory() as tmp:
            result = run_agent_task(
                self.settings,
                self.task.id,
                workspace_root=Path(tmp),
                triage_caller=lambda _prompt: self.fail("预算耗尽时不应调用模型"),
            )
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("上限", task.error)
        self.assertEqual(result["report"]["attempts"], [])
        self.assertEqual(self.runs.list_agent_runs(self.task.id), [])

    def test_stale_running_call_is_closed_before_retry(self):
        # 进程中断留下的 running 调用先标记失败，再以新的 attempt 继续。
        stale = self.runs.start_agent_run(self.task.id, "triage", 1, "old-model")
        result, _, _ = self.run_flow([triage_payload()])
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["failed", "succeeded"])
        self.assertEqual(runs[0].id, stale.id)
        self.assertEqual(runs[1].attempt, 2)
        self.assertEqual(result["report"]["status"], "preparing")

    def test_timeout_is_retried_before_success(self):
        # 单次调用超时记录为 timed_out，下一次成功仍可进入准备阶段。
        result, report, _ = self.run_flow([TimeoutError("网关超时"), triage_payload()])
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["timed_out", "succeeded"])
        self.assertEqual(result["report"]["status"], "preparing")
        self.assertEqual(
            [item["status"] for item in report["attempts"]], ["timed_out", "succeeded"]
        )

    def test_later_stage_status_is_rejected(self):
        # 当前版本只实现判断阶段，不能领取准备及之后的状态。
        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET status='preparing' WHERE id=%s", (self.task.id,)
            )
        with self.assertRaisesRegex(ExecutionError, "只能执行判断阶段"):
            run_agent_task(self.settings, self.task.id)

    def test_needs_human_requires_explicit_resume(self):
        # 人工处理中的任务不会被自动重新判断。
        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET status='needs_human' WHERE id=%s", (self.task.id,)
            )
        with self.assertRaisesRegex(ExecutionError, "tasks resume"):
            run_agent_task(self.settings, self.task.id)

    def test_baseline_task_is_rejected(self):
        # 判断阶段不能领取基线任务。
        with self.tasks.connect() as connection:
            connection.execute("UPDATE agc_tasks SET flow='baseline' WHERE id=%s", (self.task.id,))
        with self.assertRaisesRegex(ExecutionError, "不能按 agent 任务执行"):
            run_agent_task(self.settings, self.task.id)

    def test_invalid_snapshot_fails_before_claim(self):
        # 判断配置不合法时任务保持排队，不领取也不调用模型。
        with self.tasks.connect() as connection:
            connection.execute(
                'UPDATE agc_tasks SET config_snapshot=\'{"triage": {"max_attempts": 0}}\'::jsonb'
                " WHERE id=%s",
                (self.task.id,),
            )
        with self.assertRaisesRegex(ExecutionError, "重试次数"):
            run_agent_task(self.settings, self.task.id)
        task = self.task_status()
        self.assertEqual(task.status, "queued")
        self.assertIsNone(task.lease_owner)
