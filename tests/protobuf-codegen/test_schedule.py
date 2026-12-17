"""Exercise release check scheduling and failure reporting."""
import contextlib
import errno
import importlib.util
import io
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('roxum_check', ROOT / 'tools/check.py')
check = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = check
spec.loader.exec_module(check)


class Schedule(unittest.TestCase):
    def test_invalid_worker_counts_are_rejected_before_cleanup(self):
        for option in ('--jobs', '--timing-jobs'):
            for count in ('-1', '0'):
                with self.subTest(option=option, count=count), contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(sys, 'argv', ['check.py', option, count]))
                    stack.enter_context(patch.object(check.shutil, 'rmtree', side_effect=AssertionError('cleanup started')))
                    diagnostic = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                    with self.assertRaises(SystemExit) as error:
                        check.main()
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn(option, diagnostic.getvalue().splitlines()[-1])

    def test_empty_step_name_is_rejected_before_cleanup(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, 'argv', ['check.py', '--only', '']))
            stack.enter_context(patch.object(check.shutil, 'rmtree', side_effect=AssertionError('cleanup started')))
            diagnostic = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            with self.assertRaises(SystemExit) as error:
                check.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn('--only', diagnostic.getvalue().splitlines()[-1])

    def test_verification_waits_for_preparation(self):
        # Both parallel and timing-sensitive verifiers use private Python environments.
        for step in ('test-files', 'test-compression', 'test-grpc-example', 'test-protobuf-codegen'):
            with self.subTest(step=step):
                self.check_preparation_order(step)

    def check_preparation_order(self, step):
        test = next(group for group in check.TESTS if group.name == step)
        prepared = threading.Event()
        builds_finished = threading.Event()
        verification_started = threading.Event()
        observed = []

        def run_job(name, *args, **kwargs):
            if name == f'{step}/checks-{len(test.checks) - 1}':
                if not builds_finished.wait(5):
                    raise AssertionError('build phase never finished')
                # Let an incorrectly scheduled verifier expose the race. With
                # correct scheduling main is joining this preparation lane.
                verification_started.wait(0.1)
                prepared.set()
            return True

        def build_all(*args):
            builds_finished.set()
            return True

        def verify(group, allocator, opt):
            ready = prepared.is_set()
            verification_started.set()
            self.assertTrue(ready, 'verification ran before preparation finished')
            observed.append((group.name, allocator, opt))
            return True

        self.run_schedule(run_job, build_all, verify, '--only', step)
        # The multi-threaded gRPC example cannot use the interpreter.
        opts = ('speed', 'dev') if step == 'test-grpc-example' else ('speed', 'dev', 'interpreter')
        expected = [(step, allocator, opt) for allocator in ('arena', 'tracking') for opt in opts]
        self.assertCountEqual(observed, expected)

    def test_independent_work_can_overlap_preparation_and_cache_commands(self):
        # With one worker, waiting inside a verifier would block the independent test.
        tests = [
            check.Test('dependent', {}, [], check.ARENA, ('dev',), checks=[['setup']]),
            check.Test('independent', {}, [], check.ARENA, ('dev',)),
            check.Test('shared', {}, [], check.ARENA, ('dev',), checks=[['update']]),
        ]
        commands = [check.Command('cache-command', [], 'cache')]
        independent = threading.Event()
        prepared = threading.Event()
        verified = threading.Event()
        observed = []
        cache_jobs = []

        def run_job(name, *args):
            if name != 'test-e2e/readiness':
                cache_jobs.append(name)
            if name == 'shared/checks-0':
                self.assertTrue(independent.wait(5), 'independent verification blocked by preparation')
                prepared.set()
            elif name == 'cache-command':
                self.assertTrue(verified.wait(5), 'verification blocked by unrelated cache command')

        def verify(test, *args):
            observed.append(test.name)
            if test.name == 'independent':
                independent.set()
            else:
                self.assertTrue(prepared.is_set(), 'shared environment still being updated')
                verified.set()

        with patch.object(check, 'TESTS', tests), patch.object(check, 'COMMANDS', commands):
            self.run_schedule(run_job, lambda *args: None, verify)
        self.assertCountEqual(observed, [test.name for test in tests])
        self.assertEqual(cache_jobs, ['dependent/checks-0', 'shared/checks-0', 'cache-command'])

    def run_schedule(self, run_job, build_all, verify, *args):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            for name, value in [('OUT', pathlib.Path(directory)), ('LOGS', pathlib.Path(directory) / 'logs'),
                                ('run_job', run_job), ('build_all', build_all), ('verify', verify),
                                ('install_host', lambda allocator: None), ('roc_target', lambda: 'arm64musl'),
                                ('REPORT', check.Report())]:
                stack.enter_context(patch.object(check, name, value))
            stack.enter_context(patch.dict(check.os.environ, {'ROC_SRC': ''}))
            stack.enter_context(patch.object(sys, 'argv', ['check.py', '--jobs', '1', *args]))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            check.main()

    def test_failed_command_and_missing_executable_are_both_reported(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            root = pathlib.Path(directory)
            commands = [
                check.Command('first', [sys.executable, '-c', 'raise SystemExit(1)'], 'pool'),
                check.Command('second', [str(root / 'missing-check-tool')], 'pool'),
            ]
            for name, value in [('OUT', root / 'out'), ('LOGS', root / 'logs'),
                                ('TESTS', []), ('COMMANDS', commands), ('REPORT', check.Report()),
                                ('roc_target', lambda: 'arm64musl')]:
                stack.enter_context(patch.object(check, name, value))
            stack.enter_context(patch.dict(check.os.environ, {'ROC_SRC': ''}))
            stack.enter_context(patch.object(sys, 'argv', ['check.py', '--jobs', '1']))
            run_job = check.run_job

            def run_fixture(name, *args):
                if name == 'test-e2e/readiness':
                    return True
                return run_job(name, *args)

            stack.enter_context(patch.object(check, 'run_job', run_fixture))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            with self.assertRaises(SystemExit) as error:
                check.main()
            self.assertEqual(error.exception.code, 1)
            for name in ('first', 'second'):
                self.assertIn(f'===== FAIL {name} (', output.getvalue())
            diagnostic = f'Could not run {commands[1].argv[0]}: [Errno {errno.ENOENT}]'
            self.assertIn(diagnostic, (root / 'logs/second.log').read_text())
            self.assertIn(diagnostic, output.getvalue())


if __name__ == '__main__':
    unittest.main()
