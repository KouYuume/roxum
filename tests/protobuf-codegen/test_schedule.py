"""Exercise release check scheduling and failure reporting."""
import contextlib
import errno
import importlib.util
import io
import pathlib
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('roxum_check', ROOT / 'tools/check.py')
check = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = check
spec.loader.exec_module(check)


class Schedule(unittest.TestCase):
    def test_roc_fuzz_jobs_follow_the_build_target(self):
        runners = {
            'fuzz-protobuf': ['bash', 'tools/fuzz-roc-protobuf.sh'],
            'fuzz-router': ['zig', 'build', 'fuzz-router'],
        }

        def fuzz_jobs(target, *args):
            jobs = []

            def run_job(name, argv, *unused):
                if name in runners:
                    jobs.append(argv)

            self.run_schedule(run_job, lambda *args: set(), lambda *args: None, *args, target=target)
            return jobs

        for system, machine, target, supported in (
            ('darwin', 'arm64', 'arm64mac', True),
            ('darwin', 'x86_64', 'arm64mac', True),  # Python under Rosetta
            ('linux', 'x86_64', 'x64musl', True),
            ('linux', 'aarch64', 'arm64musl', False),
        ):
            host = SimpleNamespace(machine=machine)
            with patch.object(sys, 'platform', system), patch.object(check.os, 'uname', return_value=host):
                commands = runpy.run_path(str(ROOT / 'tools/check.py'))['COMMANDS']
            with self.subTest(system=system, machine=machine), patch.object(check, 'COMMANDS', commands):
                with patch.object(check, 'roc_target', return_value=target), patch.object(
                    sys, 'argv', ['check.py', '--list']
                ), contextlib.redirect_stdout(io.StringIO()) as output:
                    check.main()
                self.assertCountEqual(fuzz_jobs(target), list(runners.values()) if supported else [])
                for name, argv in runners.items():
                    self.assertEqual(output.getvalue().splitlines().count(name), int(supported))
                    if supported:
                        self.assertEqual(fuzz_jobs(target, '--only', name), [argv])
                    else:
                        with self.assertRaisesRegex(SystemExit, f'no test or command named {name}'):
                            fuzz_jobs(target, '--only', name)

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

        def run_job(name, argv, *args, **kwargs):
            if argv == test.checks[-1]:
                if not builds_finished.wait(5):
                    raise AssertionError('build phase never finished')
                # Let an incorrectly scheduled verifier expose the race. With
                # correct scheduling main is joining this preparation lane.
                verification_started.wait(0.1)
                prepared.set()
            return True

        def build_all(*args):
            builds_finished.set()
            return set()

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
            self.run_schedule(run_job, lambda *args: set(), verify)
        self.assertCountEqual(observed, [test.name for test in tests])
        self.assertEqual(cache_jobs, ['dependent/checks-0', 'shared/checks-0', 'cache-command'])

    def test_http2_setup_is_shared_only_within_one_run(self):
        groups = ['test-sse-subscription', 'test-files', 'test-compression', 'test-inbound-tls', 'test-http2-listener']
        for step in [None, *groups, 'test-m13b']:
            with self.subTest(step=step):
                setups = []

                def run_job(name, argv, *args):
                    if argv == ['bash', 'tests/http2-listener/setup.sh']:
                        setups.append(name)
                    return True

                args = ['--only', step] if step else []
                self.run_schedule(run_job, lambda *args: set(), lambda *args: None, *args)
                self.assertEqual(len(setups), 0 if step == 'test-m13b' else 1, setups)

    def test_builds_use_the_selected_host_and_keep_distinct_logs(self):
        for step, expected in [
            ('test-files', ['arena', 'tracking', 'arena']),
            ('test-protobuf-layouts', ['arena', 'tracking', 'arena']),
            ('test-m13b', ['arena']),
            ('test-abi', []),
        ]:
            with self.subTest(step=step):
                hosts = []
                names = []

                def run_job(name, argv, *args, **kwargs):
                    if argv[:3] == ['zig', 'build', 'host']:
                        hosts.append('tracking' if '-Dcontract-alloc=true' in argv else 'arena')
                        names.append(name)
                    return True

                builds = []

                def build_app(test, app, allocator, opt, target):
                    self.assertTrue(hosts, 'app build started before host installation')
                    self.assertEqual(hosts[-1], allocator, f'{test.name}/{app}-{opt}')
                    builds.append((app, allocator, opt))
                    return True

                with patch.object(check, 'build_app', build_app):
                    self.run_schedule(run_job, check.build_all, lambda *args: None, '--only', step,
                                      install_host=check.install_host)
                self.assertCountEqual(builds, [
                    (app, allocator, opt) for test in check.TESTS if test.name == step
                    for app in test.apps for allocator in test.allocators for opt in test.opts
                ])
                self.assertEqual(hosts, expected)
                self.assertEqual(len(set(names)), len(names), names)

    def test_roc_build_status_and_output(self):
        # The pinned compiler can write a runnable file even with a type error.
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            root = pathlib.Path(directory)
            compiler = root / 'fake roc'
            compiler.write_text("""#!/bin/sh
set -eu
for arg in "$@"; do
    case "$arg" in --output=*) output=${arg#--output=} ;; esac
done
if [ "$OUTPUT" != missing ]; then
    touch "$output"
    chmod "$OUTPUT" "$output"
fi
exit "$STATUS"
""")
            compiler.chmod(0o755)
            for name, value in [('ROC', str(compiler)), ('OUT', root), ('LOGS', root / 'logs'),
                                ('REPORT', check.Report())]:
                stack.enter_context(patch.object(check, name, value))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            for step in ('test-m9b-4', 'test-http2-listener', 'test-replies'):
                test = next(group for group in check.TESTS if group.name == step)
                warnings_allowed = step != 'test-replies'
                for status, output, expected in [
                    (0, '755', True), (1, '755', False), (2, '755', warnings_allowed), (3, '755', False),
                    (0, 'missing', False), (2, 'missing', False), (2, '644', False),
                ]:
                    with self.subTest(step=step, status=status, output=output), patch.dict(
                            check.os.environ, STATUS=str(status), OUTPUT=output):
                        # An old binary must not stand in for this invocation's output.
                        path = check.executable(test, 'app', 'arena', 'dev')
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.touch()
                        path.chmod(0o755)
                        check.build_app(test, 'app', 'arena', 'dev', 'arm64mac')
                        self.assertEqual(check.REPORT.rows[-1][2], expected)

    def test_failed_build_skips_only_its_variant(self):
        # A verifier needs all apps in the variant, including the second one.
        test = check.Test('fixture', {'first': 'a', 'second': 'b'}, [], check.ARENA, ('dev', 'speed'))
        observed = []

        def run_job(name, *args, **kwargs):
            passed = name != 'build/fixture/second-arena-dev'
            check.REPORT.add(name, 0, passed)
            return passed

        def verify(group, allocator, opt):
            observed.append(opt)

        with patch.object(check, 'TESTS', [test]), self.assertRaises(SystemExit) as error:
            self.run_schedule(run_job, check.build_all, verify, '--only', test.name)
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(observed, ['speed'])

    def test_docs_cleanup_preserves_compiler_status(self):
        guide = next(test for test in check.TESTS if test.name == 'test-m13b')
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            compiler = root / 'fake roc'
            compiler.write_text("""#!/bin/bash
set -eu
[[ "$1" == docs && "$2" == platform/main.roc ]]
out=${3#--output=}
[[ -d "$out" && "$out" == "$TMPDIR"/* ]]
echo "$out" > "$TMPDIR/observed"
touch "$out/index.html"
exit "$RESULT"
""")
            compiler.chmod(0o755)
            for status in (0, 7):
                with self.subTest(status=status):
                    env = dict(check.os.environ, TMPDIR=directory, ROC_BIN=str(compiler), RESULT=str(status))
                    result = subprocess.run(guide.checks[-1], cwd=ROOT, env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, status, result.stderr)
                    observed = root / 'observed'
                    self.assertTrue(observed.exists(), 'the docs compiler did not run')
                    self.assertFalse(pathlib.Path(observed.read_text().strip()).exists())
                    observed.unlink()

    def run_schedule(self, run_job, build_all, verify, *args, install_host=lambda allocator: None, target='arm64musl'):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            for name, value in [('OUT', pathlib.Path(directory)), ('LOGS', pathlib.Path(directory) / 'logs'),
                                ('run_job', run_job), ('build_all', build_all), ('verify', verify),
                                ('install_host', install_host), ('roc_target', lambda: target),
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
