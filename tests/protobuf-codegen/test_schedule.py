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
        prepared = threading.Event()
        builds_finished = threading.Event()
        verification_started = threading.Event()
        observed = []

        def run_job(name, *args, **kwargs):
            if name.startswith('test-protobuf-codegen/checks-'):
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

        def verify(*args):
            observed.append(prepared.is_set())
            verification_started.set()
            return True

        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            for name, value in [('OUT', pathlib.Path(directory)), ('LOGS', pathlib.Path(directory) / 'logs'),
                                ('run_job', run_job), ('build_all', build_all), ('verify', verify),
                                ('install_host', lambda allocator: None), ('roc_target', lambda: 'arm64mac')]:
                stack.enter_context(patch.object(check, name, value))
            stack.enter_context(patch.object(sys, 'argv', ['check.py', '--only', 'test-protobuf-codegen']))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            check.main()
        self.assertEqual(observed, [True] * 6, 'verification ran before the private Python/bindings were ready')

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
