import json
import subprocess
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import SecretStr

from agent_git_closure.agents.triage import TriageCall
from agent_git_closure.db.run_store import RunStore
from agent_git_closure.db.task_store import TaskStore
from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.executor import ExecutorResult
from agent_git_closure.execution.workspace import PreparedWorkspace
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


def git(repo, *args):
    # 在测试仓库执行 git，失败时直接暴露输出。
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def create_task_repo(root, task_id):
    # 建立一个带基线提交和任务分支的本地仓库，代替真实克隆。
    repo = Path(root) / "tasks" / str(task_id) / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    base_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", f"agc/task-{task_id}")
    return PreparedWorkspace(path=repo, base_branch="main", base_sha=base_sha)


class FakeExecutor:
    # 用可控结果代替真实 pi 和 Docker，记录每次请求。
    def __init__(
        self,
        status="succeeded",
        *,
        change=True,
        error=None,
        on_run=None,
    ):
        self.status = status
        self.change = change
        self.error = error
        self.on_run = on_run
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        request.artifact_dir.mkdir(parents=True, exist_ok=True)
        log_path = request.artifact_dir / "executor.log"
        log_path.write_text("执行器替身运行\n", encoding="utf-8")
        if self.on_run is not None:
            self.on_run(request)
        if self.change:
            (request.workspace / "fix.txt").write_text("fixed\n", encoding="utf-8")
        return ExecutorResult(
            status=self.status,
            summary="执行器替身完成",
            changed_files=["fix.txt"] if self.change else [],
            usage={"total_tokens": 20, "cost": {"total": 0.02}},
            error=self.error,
            artifacts={"log": str(log_path)},
            cost_usd=Decimal("0.02"),
        )


class AgentTaskFlowTests(PostgresTestCase):
    def setUp(self):
        # 准备一个 agent 任务，判断和开发配置都使用测试替身。
        super().setUp()
        self.settings = self.settings.model_copy(
            update={
                "triage_base_url": "http://127.0.0.1:3425/v1",
                "pi_base_url": "http://host.docker.internal:3425/v1",
                "pi_timeout_seconds": 30,
            }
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
                "executor": {
                    "adapter": "pi",
                    "version": "1.7.0",
                    "image": "agc-pi:test",
                    "provider": "magpie",
                    "model": "dev-model",
                    "thinking": "low",
                    "timeout_seconds": 30,
                },
                "triage": {
                    "provider": "magpie",
                    "model": "triage-model",
                    "timeout_seconds": 5,
                    "max_attempts": 2,
                },
            },
            budget={"max_cost_usd": 1, "max_seconds": 600, "max_rounds": 2},
        )

    def run_flow(self, outcomes, executor=None):
        # 用固定结果序列代替模型调用，返回结果、报告、提示词和执行器。
        prompts = []
        queue = list(outcomes)
        executor = executor or FakeExecutor()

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

        def prepare(_settings, task_id, _repository, *, root):
            return create_task_repo(root, task_id)

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        with patch(
            "agent_git_closure.services.task_development.prepare_workspace",
            side_effect=prepare,
        ):
            result = run_agent_task(
                self.settings,
                self.task.id,
                workspace_root=root,
                triage_caller=caller,
                executor=executor,
            )
        report_path = root / "tasks" / str(self.task.id) / "report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.last_root = root
        return result, report, prompts, executor

    def task_status(self):
        # 读取最新任务状态，避免使用领取前的旧对象。
        return self.tasks.get(self.task.id)

    def test_missing_info_goes_to_human_without_workspace(self):
        # 信息不足时停在 needs_human，不创建容器或工作区。
        result, report, prompts, executor = self.run_flow(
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
        self.assertEqual(executor.requests, [])
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["succeeded"])
        self.assertEqual(task.used_cost_usd, Decimal("0.010000"))

    def test_incomplete_result_retries_then_goes_to_human(self):
        # 故障类问题两次都没有复现步骤，重试后转人工并保留两次费用。
        result, report, prompts, _ = self.run_flow(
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
        result, report, prompts, _ = self.run_flow(["不是 JSON", "仍然不是 JSON"])
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("已尝试 2 次", task.error)
        self.assertEqual(len(prompts), 2)
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["invalid_output", "invalid_output"])
        self.assertEqual(task.used_cost_usd, Decimal("0.020000"))
        self.assertEqual([item["status"] for item in report["attempts"]], ["invalid_output"] * 2)

    def test_pass_runs_development_and_stops_at_testing(self):
        # 判断通过后准备本地工作区、生成候选提交，并停在测试阶段之前。
        result, report, _, executor = self.run_flow([triage_payload()])
        task = self.task_status()
        self.assertEqual(task.status, "testing")
        self.assertIsNone(task.error)
        self.assertIsNotNone(task.candidate_sha)
        self.assertEqual(task.current_round, 1)
        self.assertEqual(task.used_cost_usd, Decimal("0.030000"))
        self.assertEqual(report["stage"], "development")
        self.assertEqual(report["status"], "testing")
        self.assertIn("测试阶段尚未实现", report["note"])
        self.assertTrue(report["triage"]["actionable"])
        self.assertEqual(report["development"]["model"], "dev-model")
        self.assertEqual(report["development"]["candidate_sha"], task.candidate_sha)
        self.assertEqual(report["workspace"]["branch"], f"agc/task-{self.task.id}")
        self.assertEqual(result["task"]["status"], "testing")
        self.assertEqual(len(executor.requests), 1)
        self.assertEqual(executor.requests[0].config.model, "dev-model")
        self.assertEqual(report["development"]["changed_files"], ["fix.txt"])
        rounds = self.runs.list_rounds(self.task.id)
        self.assertEqual(
            [(item.status, item.candidate_sha) for item in rounds],
            [("testing", task.candidate_sha)],
        )
        development = [
            run for run in self.runs.list_agent_runs(self.task.id) if run.role == "development"
        ]
        self.assertEqual([run.status for run in development], ["succeeded"])
        self.assertEqual(development[0].round_id, rounds[0].id)

    def test_executor_failure_goes_to_human_and_fails_round(self):
        # 执行器失败时结束当前轮次，任务转人工，不生成候选提交。
        executor = FakeExecutor(status="failed", change=False, error="pi 退出码 1")
        result, report, _, _ = self.run_flow([triage_payload()], executor=executor)
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("pi 退出码 1", task.error)
        self.assertIsNone(task.candidate_sha)
        self.assertEqual(report["development"]["status"], "failed")
        rounds = self.runs.list_rounds(self.task.id)
        self.assertEqual([item.status for item in rounds], ["failed"])
        development = [
            run for run in self.runs.list_agent_runs(self.task.id) if run.role == "development"
        ]
        self.assertEqual([run.status for run in development], ["failed"])

    def test_no_changes_goes_to_human_without_candidate(self):
        # 执行器没有改动时本轮失败，任务需要人工检查，不产生候选 SHA。
        executor = FakeExecutor(status="no_changes", change=False, error="没有产生代码改动")
        result, report, _, _ = self.run_flow([triage_payload()], executor=executor)
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIsNone(task.candidate_sha)
        self.assertEqual(report["development"]["status"], "no_changes")
        self.assertEqual([item.status for item in self.runs.list_rounds(self.task.id)], ["failed"])

    def test_branch_switch_is_rejected_as_failed(self):
        # 执行器切换分支后拒绝生成候选提交，任务转 failed。
        def switch_branch(request):
            git(request.workspace, "checkout", "-b", "unexpected")

        executor = FakeExecutor(on_run=switch_branch)
        result, report, _, _ = self.run_flow([triage_payload()], executor=executor)
        task = self.task_status()
        self.assertEqual(task.status, "failed")
        self.assertIn("分支已被切换", task.error)
        self.assertIsNone(task.candidate_sha)
        self.assertEqual(report["development"]["status"], "succeeded")

    def test_history_rewrite_is_rejected_as_failed(self):
        # 基线提交被改写后不能生成候选提交。
        def rewrite_history(request):
            (request.workspace / "README.md").write_text("rewritten\n", encoding="utf-8")
            git(request.workspace, "add", "README.md")
            git(request.workspace, "commit", "--amend", "-m", "rewritten base")

        executor = FakeExecutor(on_run=rewrite_history)
        result, _, _, _ = self.run_flow([triage_payload()], executor=executor)
        task = self.task_status()
        self.assertEqual(task.status, "failed")
        self.assertIn("历史可能被改写", task.error)

    def test_cancel_during_executor_marks_task_cancelled(self):
        # 执行器运行期间写入取消标记，返回后按取消收尾。
        def cancel_task(_request):
            self.tasks.cancel(self.task.id)

        executor = FakeExecutor(on_run=cancel_task)
        result, report, _, _ = self.run_flow([triage_payload()], executor=executor)
        task = self.task_status()
        self.assertEqual(task.status, "cancelled")
        self.assertIsNotNone(task.cancel_requested_at)
        self.assertEqual(report["status"], "cancelled")
        self.assertEqual(
            [item.status for item in self.runs.list_rounds(self.task.id)], ["cancelled"]
        )
        development = [
            run for run in self.runs.list_agent_runs(self.task.id) if run.role == "development"
        ]
        self.assertEqual([run.status for run in development], ["cancelled"])

    def test_cancel_during_triage_wins_at_stage_boundary(self):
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
                executor=FakeExecutor(),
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
                executor=FakeExecutor(),
            )
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("上限", task.error)
        self.assertEqual(result["report"]["attempts"], [])
        self.assertEqual(self.runs.list_agent_runs(self.task.id), [])

    def test_stale_running_triage_call_is_closed_before_retry(self):
        # 进程中断留下的 running 判断调用先标记失败，再以新的 attempt 继续。
        stale = self.runs.start_agent_run(self.task.id, "triage", 1, "old-model")
        result, _, _, _ = self.run_flow([triage_payload()])
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["failed", "succeeded", "succeeded"])
        self.assertEqual(runs[0].id, stale.id)
        self.assertEqual(runs[1].attempt, 2)
        self.assertEqual(result["report"]["status"], "testing")

    def test_timeout_is_retried_before_development(self):
        # 单次调用超时记录为 timed_out，下一次成功仍可进入开发。
        result, report, _, _ = self.run_flow([TimeoutError("网关超时"), triage_payload()])
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual([run.status for run in runs], ["timed_out", "succeeded", "succeeded"])
        self.assertEqual(result["report"]["status"], "testing")
        self.assertEqual(
            [item["status"] for item in report["attempts"]], ["timed_out", "succeeded"]
        )

    def test_coding_recovery_restarts_round_and_reuses_triage_result(self):
        # 开发中断后结束旧轮次，复用已成功的判断结果并重新准备下一轮。
        run = self.runs.start_agent_run(self.task.id, "triage", 1, "triage-model")
        self.runs.finish_agent_run(run.id, "succeeded", result=triage_payload())
        old_round = self.runs.start_round(self.task.id, "initial", "old-base")
        stale = self.runs.start_agent_run(
            self.task.id,
            "development",
            1,
            "dev-model",
            round_id=old_round.id,
        )
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET status='coding', lease_owner='old',
                          lease_expires_at=now() - interval '1 minute',
                          current_round=1
                    WHERE id=%s""",
                (self.task.id,),
            )
        result, report, _, _ = self.run_flow([])
        task = self.task_status()
        self.assertEqual(task.status, "testing")
        self.assertEqual(report["triage"]["actionable"], True)
        rounds = self.runs.list_rounds(self.task.id)
        self.assertEqual([item.status for item in rounds], ["failed", "testing"])
        self.assertEqual(rounds[1].trigger, "manual_retry")
        runs = self.runs.list_agent_runs(self.task.id)
        self.assertEqual(runs[1].id, stale.id)
        self.assertEqual(runs[1].status, "failed")
        self.assertEqual(
            [item.status for item in runs if item.role == "development"],
            [
                "failed",
                "succeeded",
            ],
        )

    def test_coding_recovery_with_recorded_candidate_advances_task(self):
        # 轮次已写入候选提交但任务还停在 coding 时，只补写 testing，不重复调用执行器。
        run = self.runs.start_agent_run(self.task.id, "triage", 1, "triage-model")
        self.runs.finish_agent_run(run.id, "succeeded", result=triage_payload())
        round_item = self.runs.start_round(self.task.id, "initial", "a" * 40)
        self.runs.record_candidate(round_item.id, "b" * 40)
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET status='coding', lease_owner='old',
                          lease_expires_at=now() - interval '1 minute',
                          current_round=1
                    WHERE id=%s""",
                (self.task.id,),
            )
        result, report, prompts, executor = self.run_flow([])
        task = self.task_status()
        self.assertEqual(task.status, "testing")
        self.assertEqual(task.candidate_sha, "b" * 40)
        self.assertEqual(report["development"]["status"], "recovered")
        self.assertEqual(result["report"]["candidate_sha"], "b" * 40)
        self.assertEqual(prompts, [])
        self.assertEqual(executor.requests, [])
        self.assertEqual([item.status for item in self.runs.list_rounds(self.task.id)], ["testing"])

    def test_secret_in_development_artifact_fails_task(self):
        # 开发产物命中密钥时原地脱敏并把任务转 failed，不生成候选提交。
        self.settings = self.settings.model_copy(
            update={"pi_api_key": SecretStr("gateway-key-123")}
        )

        def write_secret(request):
            (request.artifact_dir / "executor.log").write_text(
                "token=gateway-key-123\n", encoding="utf-8"
            )

        executor = FakeExecutor(on_run=write_secret)
        result, report, _, _ = self.run_flow([triage_payload()], executor=executor)
        task = self.task_status()
        self.assertEqual(task.status, "failed")
        self.assertIn("密钥", task.error)
        self.assertIsNone(task.candidate_sha)
        self.assertTrue(report["development"]["secret_scan"])
        log_path = Path(report["development"]["secret_scan"][0])
        self.assertNotIn("gateway-key-123", log_path.read_text(encoding="utf-8"))

    def test_preparing_recovery_reuses_triage_result(self):
        # 任务停在 preparing 时复用已成功的判断结果，重新准备并进入开发。
        run = self.runs.start_agent_run(self.task.id, "triage", 1, "triage-model")
        self.runs.finish_agent_run(run.id, "succeeded", result=triage_payload())
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET status='preparing', lease_owner='old',
                          lease_expires_at=now() - interval '1 minute'
                    WHERE id=%s""",
                (self.task.id,),
            )
        result, report, prompts, _ = self.run_flow([])
        task = self.task_status()
        self.assertEqual(task.status, "testing")
        self.assertEqual(prompts, [])
        self.assertTrue(report["triage"]["actionable"])
        self.assertEqual(len(self.runs.list_agent_runs(self.task.id)), 2)

    def test_max_rounds_after_interruption_goes_to_human(self):
        # 轮次达到上限时不再重新准备，任务转人工等待处理。
        triage = self.runs.start_agent_run(self.task.id, "triage", 1, "triage-model")
        self.runs.finish_agent_run(triage.id, "succeeded", result=triage_payload())
        old_round = self.runs.start_round(self.task.id, "initial", "old-base")
        self.runs.start_agent_run(
            self.task.id,
            "development",
            1,
            "dev-model",
            round_id=old_round.id,
        )
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET status='coding', lease_owner='old',
                          lease_expires_at=now() - interval '1 minute',
                          current_round=1,
                          budget='{"max_rounds": 1}'::jsonb
                    WHERE id=%s""",
                (self.task.id,),
            )
        result, report, _, executor = self.run_flow([])
        task = self.task_status()
        self.assertEqual(task.status, "needs_human")
        self.assertIn("轮次上限", task.error)
        self.assertEqual(executor.requests, [])
        self.assertEqual([item.status for item in self.runs.list_rounds(self.task.id)], ["failed"])

    def test_later_stage_status_is_rejected(self):
        # 当前版本不执行测试及之后的阶段，也不能领取这些状态。
        with self.tasks.connect() as connection:
            connection.execute("UPDATE agc_tasks SET status='testing' WHERE id=%s", (self.task.id,))
        with self.assertRaisesRegex(ExecutionError, "测试及之后的阶段尚未实现"):
            run_agent_task(self.settings, self.task.id, executor=FakeExecutor())
        task = self.task_status()
        self.assertEqual(task.status, "testing")
        self.assertIsNone(task.lease_owner)

    def test_needs_human_requires_explicit_resume(self):
        # 人工处理中的任务不会被自动重新判断。
        with self.tasks.connect() as connection:
            connection.execute(
                "UPDATE agc_tasks SET status='needs_human' WHERE id=%s", (self.task.id,)
            )
        with self.assertRaisesRegex(ExecutionError, "tasks resume"):
            run_agent_task(self.settings, self.task.id, executor=FakeExecutor())

    def test_baseline_task_is_rejected(self):
        # 判断和开发阶段不能领取基线任务。
        with self.tasks.connect() as connection:
            connection.execute("UPDATE agc_tasks SET flow='baseline' WHERE id=%s", (self.task.id,))
        with self.assertRaisesRegex(ExecutionError, "不能按 agent 任务执行"):
            run_agent_task(self.settings, self.task.id, executor=FakeExecutor())

    def test_invalid_snapshot_fails_before_claim(self):
        # 判断配置不合法时任务保持排队，不领取也不调用模型。
        with self.tasks.connect() as connection:
            connection.execute(
                'UPDATE agc_tasks SET config_snapshot=\'{"triage": {"max_attempts": 0}}\'::jsonb'
                " WHERE id=%s",
                (self.task.id,),
            )
        with self.assertRaisesRegex(ExecutionError, "重试次数"):
            run_agent_task(self.settings, self.task.id, executor=FakeExecutor())
        task = self.task_status()
        self.assertEqual(task.status, "queued")
        self.assertIsNone(task.lease_owner)

    def test_invalid_executor_snapshot_fails_before_claim(self):
        # 执行器配置不合法时同样在领取前失败。
        with self.tasks.connect() as connection:
            connection.execute(
                """UPDATE agc_tasks
                      SET config_snapshot=jsonb_set(
                          config_snapshot, '{executor,adapter}', '"unknown"')
                    WHERE id=%s""",
                (self.task.id,),
            )
        with self.assertRaisesRegex(ExecutionError, "adapter"):
            run_agent_task(self.settings, self.task.id, executor=FakeExecutor())
        task = self.task_status()
        self.assertEqual(task.status, "queued")
        self.assertIsNone(task.lease_owner)


if __name__ == "__main__":
    unittest.main()
