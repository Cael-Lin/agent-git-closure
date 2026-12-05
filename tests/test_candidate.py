import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_git_closure.execution.errors import ExecutionError
from agent_git_closure.execution.workspace import finalize_candidate


def git(repo, *args):
    # 在测试仓库执行 git，并返回去掉首尾空白的输出。
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class CandidateCommitTests(unittest.TestCase):
    def make_repo(self):
        # 建立带基线提交和任务分支的临时仓库。
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repo = Path(directory.name)
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "-m", "base")
        base_sha = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-b", "agc/task-1")
        return repo, base_sha

    def test_uncommitted_changes_are_committed_with_fixed_identity(self):
        # 执行器只改文件时，应用补提交并返回候选 SHA。
        repo, base_sha = self.make_repo()
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        (repo / "new.txt").write_text("new\n", encoding="utf-8")

        candidate = finalize_candidate(repo, base_sha, "agc/task-1", "候选提交")

        self.assertEqual(candidate.status, "committed")
        self.assertEqual(candidate.branch, "agc/task-1")
        self.assertNotEqual(candidate.head_sha, base_sha)
        self.assertEqual(candidate.changed_files, ["README.md", "new.txt"])
        self.assertEqual(candidate.commits, 1)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual(git(repo, "log", "-1", "--format=%an"), "agent-git-closure")
        self.assertEqual(git(repo, "log", "-1", "--format=%s"), "候选提交")

    def test_executor_commit_is_preserved(self):
        # 执行器自己提交时保留原提交，不重复生成候选提交。
        repo, base_sha = self.make_repo()
        (repo / "README.md").write_text("committed by pi\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "-m", "pi change")

        candidate = finalize_candidate(repo, base_sha, "agc/task-1", "候选提交")

        self.assertEqual(candidate.status, "committed")
        self.assertEqual(candidate.commits, 1)
        self.assertEqual(candidate.changed_files, ["README.md"])
        self.assertEqual(git(repo, "log", "-1", "--format=%s"), "pi change")
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_no_net_changes_returns_no_changes(self):
        # 工作区与基线一致时不产生候选提交，也不生成空提交。
        repo, base_sha = self.make_repo()
        candidate = finalize_candidate(repo, base_sha, "agc/task-1", "候选提交")
        self.assertEqual(candidate.status, "no_changes")
        self.assertEqual(candidate.head_sha, base_sha)
        self.assertEqual(candidate.changed_files, [])
        self.assertEqual(candidate.commits, 0)
        self.assertEqual(git(repo, "rev-parse", "HEAD"), base_sha)

    def test_switched_branch_is_rejected(self):
        # 执行器切换分支后拒绝提交，避免候选提交落到错误分支。
        repo, base_sha = self.make_repo()
        git(repo, "checkout", "-b", "unexpected")
        (repo / "README.md").write_text("changed\n", encoding="utf-8")

        with self.assertRaisesRegex(ExecutionError, "分支已被切换"):
            finalize_candidate(repo, base_sha, "agc/task-1", "候选提交")

    def test_rewritten_history_is_rejected(self):
        # 基线提交不再是 HEAD 的祖先时拒绝生成候选提交。
        repo, base_sha = self.make_repo()
        (repo / "README.md").write_text("rewritten\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "--amend", "-m", "rewritten base")

        with self.assertRaisesRegex(ExecutionError, "祖先"):
            finalize_candidate(repo, base_sha, "agc/task-1", "候选提交")

    def test_missing_workspace_is_rejected(self):
        # 工作区不存在时给出明确错误。
        with self.assertRaisesRegex(ExecutionError, "工作区不存在"):
            finalize_candidate(Path("/tmp/agc-missing-workspace"), "abc", "agc/task-1", "候选提交")


if __name__ == "__main__":
    unittest.main()
