"""Verify ownership when a fixture fails before its Server constructor returns."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from roxum_process import stop


def verifier(suite):
    spec = spec_from_file_location(suite, Path(__file__).resolve().parents[1] / suite / "verify.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StartupFailure:
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.args = self.arguments(directory)
        launch = subprocess.Popen

        def start(args, **kwargs):
            if args[0] != "unused":
                return launch(args, **kwargs)
            self.stderr = kwargs["stderr"]
            self.addCleanup(self.stderr.close)
            if self.port is None:
                raise OSError("launch failed")
            script = f"import time; print({self.port!r}, flush=True); time.sleep(60)"
            self.process = launch([sys.executable, "-c", script], **kwargs)
            self.addCleanup(self.process.stdout.close)
            self.addCleanup(stop, self.process)
            return self.process

        self.enterContext(patch.object(subprocess, "Popen", side_effect=start))

    def test_launch_failure(self):
        self.port = None
        with self.assertRaisesRegex(OSError, "launch failed"):
            self.verify.Server(*self.args)
        self.assertTrue(self.stderr.closed)

    def assert_startup_failure(self, error, message):
        with self.assertRaisesRegex(error, message):
            self.verify.Server(*self.args)
        self.assertIsNotNone(self.process.returncode)
        self.assertTrue(self.process.stdout.closed)
        self.assertTrue(self.stderr.closed)

    def test_invalid_port(self):
        self.port = "bad-port"
        self.assert_startup_failure(ValueError, "bad-port")


class Debug(StartupFailure, unittest.TestCase):
    verify = verifier("debug")

    def arguments(self, directory):
        return "unused", []

    def test_no_workers(self):
        self.port = 12345
        self.assert_startup_failure(RuntimeError, "no worker")


class GracefulShutdown(StartupFailure, unittest.TestCase):
    verify = verifier("graceful-shutdown")

    def arguments(self, directory):
        return "unused", directory, 12345, 20000


if __name__ == "__main__":
    unittest.main()
