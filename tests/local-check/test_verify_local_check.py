"""tools/verify_local_check.py in a scratch repository: which commits may be
pushed, and which agent commands are refused."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from integration_manifest import package_files  # noqa: E402
from protobuf_distribution import source_files  # noqa: E402
from verify_local_check import CHECKED_MARKDOWN  # noqa: E402

SCRIPT = ROOT / "tools" / "verify_local_check.py"
ZERO = "0" * 40
DISTRIBUTION = "libraries/roc-protobuf/DISTRIBUTION.md"


class RunnerTests(unittest.TestCase):
    def test_repeated_only_cannot_silently_drop_a_group(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools/check.py"), "--list",
                                 "--only", "test-files", "--only", "test-cookie"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--only can be specified once", result.stderr)

    def test_optimized_python_cannot_run_checks(self):
        result = subprocess.run([sys.executable, "-O", str(ROOT / "tools/check.py"), "--list"],
                                text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("require Python assertions", result.stderr)


class PackageInputs(unittest.TestCase):
    def test_checked_initializer_sources(self):
        self.assertIn("docs/guides/middleware.md", CHECKED_MARKDOWN)
        for name in ("rate-limit", "concurrency-limit", "http-client", "postgres"):
            self.assertIn(f"integrations/roxum-{name}/README.md", CHECKED_MARKDOWN)

    def test_integration_package_excludes_markdown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "main.roc"
            root.touch()
            (root.parent / "docs").mkdir()
            for name in ("README.md", "docs/guide.md"):
                (root.parent / name).touch()
            self.assertEqual(package_files(root), [root])

    def test_protobuf_markdown_is_present_and_checked(self):
        markdown = [path for path in source_files() if path.suffix == ".md"]
        self.assertIn(Path(DISTRIBUTION), markdown)
        for path in markdown:
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file())
                self.assertIn(path.as_posix(), CHECKED_MARKDOWN)


class LocalCheck(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        (self.root / "tools").mkdir()
        shutil.copy(SCRIPT, self.root / "tools" / "verify_local_check.py")
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        self.write(".gitignore", "zig-out/\n")
        self.write("app.roc", "app\n")
        self.write("README.md", "readme\n")
        self.write("CHANGELOG.md", "# Changelog\n")
        self.commit("first")

    def tearDown(self):
        self.directory.cleanup()

    def git(self, *arguments):
        return subprocess.run(["git", *arguments], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.root / name).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def record_pass(self):
        record = self.root / "zig-out" / "check-passed.json"
        record.parent.mkdir(exist_ok=True)
        record.write_text(json.dumps({"tree": self.git("rev-parse", "HEAD^{tree}"), "target": "test"}))

    def run_script(self, mode, stdin):
        return subprocess.run(["python3", str(self.root / "tools" / "verify_local_check.py"), mode],
                              cwd=self.root, input=stdin, capture_output=True, text=True)

    def push(self, commit):
        return self.run_script("pre-push", f"refs/heads/main {commit} refs/heads/main {ZERO}\n").returncode

    def agent(self, command):
        return self.run_script("agent-hook", json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})).returncode


class ChangedFiles(LocalCheck):
    def setUp(self):
        super().setUp()
        (self.root / DISTRIBUTION).parent.mkdir(parents=True)
        self.write(DISTRIBUTION, "package instructions\n")
        self.base = self.commit("distribution guide")
        self.record_pass()

    def check_change(self, expected):
        candidate = self.commit("candidate")
        self.assertEqual(self.push(candidate), 1 if expected else 0)
        self.assertEqual(self.agent("gh pr create --fill"), 2 if expected else 0)
        result = subprocess.run(["python3", "tools/verify_local_check.py", "ci", self.base],
                                cwd=self.root, check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout, "checked=true\n" if expected else "checked=false\n")

    def test_accepts_a_change_to_markdown_alone(self):
        self.write("README.md", "changed\n")
        self.check_change(False)

    def test_refuses_a_change_to_the_changelog(self):
        self.write("CHANGELOG.md", "# Changelog\n\n## Unreleased\n")
        self.check_change(True)

    def test_refuses_a_change_to_code(self):
        self.write("app.roc", "changed\n")
        self.check_change(True)

    def test_distribution_edit(self):
        self.write(DISTRIBUTION, "changed\n")
        self.check_change(True)

    def test_distribution_deletion(self):
        (self.root / DISTRIBUTION).unlink()
        self.check_change(True)

    def test_distribution_renamed_to_ordinary_markdown(self):
        (self.root / DISTRIBUTION).rename(self.root / "guide.md")
        self.check_change(True)

    def test_ordinary_markdown_with_the_same_filename(self):
        self.write("DISTRIBUTION.md", "unrelated\n")
        self.check_change(False)

    def test_non_ascii_markdown(self):
        self.git("config", "core.quotePath", "true")
        self.write("日本語.md", "guide\n")
        self.check_change(False)

    def test_trailing_space_is_part_of_the_extension(self):
        self.write("guide.md ", "changed\n")
        self.check_change(True)

    def test_markdown_and_code(self):
        self.write("README.md", "changed\n")
        self.write("app.roc", "changed\n")
        self.check_change(True)


class PrePush(LocalCheck):
    def test_refuses_when_nothing_has_passed(self):
        self.assertEqual(self.push(self.git("rev-parse", "HEAD")), 1)

    def test_accepts_the_tree_that_passed(self):
        self.record_pass()
        self.assertEqual(self.push(self.git("rev-parse", "HEAD")), 0)

    def test_accepts_the_same_tree_under_another_commit(self):
        self.record_pass()
        self.git("commit", "-q", "--amend", "-m", "reworded")
        self.assertEqual(self.push(self.git("rev-parse", "HEAD")), 0)

    def test_ignores_a_branch_deletion(self):
        result = self.run_script("pre-push", f"(delete) {ZERO} refs/heads/old {self.git('rev-parse', 'HEAD')}\n")
        self.assertEqual(result.returncode, 0)


class AgentHook(LocalCheck):
    def test_refuses_a_pull_request_for_an_unverified_head(self):
        self.assertEqual(self.agent("gh pr create --fill"), 2)

    def test_allows_a_pull_request_for_a_verified_head(self):
        self.record_pass()
        self.assertEqual(self.agent("gh pr create --fill"), 0)

    def test_refuses_a_push_without_the_hook_installed(self):
        self.assertEqual(self.agent("git push origin main"), 2)

    def test_allows_a_push_with_the_hook_installed(self):
        self.git("config", "core.hooksPath", ".githooks")
        self.assertEqual(self.agent("git push origin main"), 0)

    def test_refuses_skipping_the_hook(self):
        self.git("config", "core.hooksPath", ".githooks")
        for command in ("git push --no-verify origin main", "git -c core.hooksPath=/dev/null push origin main"):
            with self.subTest(command=command):
                self.assertEqual(self.agent(command), 2)

    def test_finds_the_commands_in_a_command_line(self):
        for command in ("cd /tmp && git push origin main", "X=1 git push", "git -C . push", "/usr/bin/git push",
                        "make; gh pr create --fill", "(gh pr create)"):
            with self.subTest(command=command):
                self.assertEqual(self.agent(command), 2)

    def test_allows_other_commands(self):
        for command in ("git status", "zig build test", "echo push", "echo gh pr create",
                        'git commit -m "Refuse to push; gh pr create"', "git log --grep push", "git stash push"):
            with self.subTest(command=command):
                self.assertEqual(self.agent(command), 0)


if __name__ == "__main__":
    unittest.main()
