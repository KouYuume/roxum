"""PostgreSQL fixture ownership across startup, failure, and normal shutdown."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import postgres_server as pg


CONTAINER = "a" * 64


class StartupTests(unittest.TestCase):
    def exercise(self, backend, failure, expected_cleanup, shutdown="ok"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("server.pem", "server.key"):
                (root / name).write_text("fixture")
            staging = root / "staging"
            staging.mkdir()
            cleanup = []

            def step(name):
                if name == failure:
                    raise RuntimeError(f"failed at {name}")

            def command(argv, **kwargs):
                program = Path(argv[0]).name
                if program == "docker":
                    name = argv[1]
                elif program == "pg_ctl":
                    name = argv[-1]
                else:
                    name = program
                step(name)
                if name == "run" and failure == "interrupted":
                    Path(argv[argv.index("--cidfile") + 1]).write_text(CONTAINER)
                    step("interrupted")
                if name == "initdb":
                    (staging / "data").mkdir()
                if name in ("stop", "rm"):
                    self.assertTrue(staging.is_dir())
                    cleanup.append(argv)
                    if shutdown != "ok":
                        return subprocess.CompletedProcess(argv, 1, "", "stop failed")
                if name == "status":
                    return subprocess.CompletedProcess(argv, 3 if shutdown == "gone" else 0)
                if name == "ps":
                    self.assertIn(f"id={CONTAINER}", argv)
                    return subprocess.CompletedProcess(argv, 0, "" if shutdown == "gone" else CONTAINER)
                output = "database system is ready to accept connections\n" * 2 if name == "logs" else CONTAINER
                return subprocess.CompletedProcess(argv, 0, output, "")

            def start():
                if backend == "local":
                    return pg.LocalServer(root, root)
                return pg.DockerServer(root)

            with (
                patch.object(pg.tempfile, "mkdtemp", return_value=str(staging)),
                patch.object(pg.os, "geteuid", return_value=1000),
                patch.object(pg, "free_port", return_value=5432),
                patch.object(pg.subprocess, "run", side_effect=command),
                patch.object(pg, "wait_until_ready", side_effect=lambda port: step("ready")),
            ):
                if failure:
                    with self.assertRaisesRegex(RuntimeError, f"failed at {failure}"):
                        start()
                else:
                    server = start()
                    self.assertTrue(staging.is_dir())
                    self.assertFalse(cleanup)
                    if shutdown == "running":
                        with self.assertRaisesRegex(RuntimeError, "stop failed"):
                            server.stop()
                        self.assertTrue(staging.exists())
                        self.assertEqual(len(cleanup), 1)
                        return
                    server.stop()
                    server.stop()
            self.assertFalse(staging.exists())
            if not expected_cleanup:
                self.assertEqual(cleanup, [])
            elif backend == "local":
                self.assertEqual(cleanup, [[str(root / "pg_ctl"), "-D", str(staging / "data"),
                                            "-m", "immediate", "stop"]])
            else:
                self.assertEqual(cleanup, [["docker", "rm", "-f", CONTAINER]])

    def test_local(self):
        # Even an unsuccessful pg_ctl start may have launched a postmaster.
        for failure in ("initdb", "start", "ready", "psql", None):
            with self.subTest(failure=failure):
                self.exercise("local", failure, expected_cleanup=failure != "initdb")

    def test_docker(self):
        # Only failures after creation have a container ID to clean up.
        for failure in ("run", "interrupted", "logs", "ready", None):
            with self.subTest(failure=failure):
                self.exercise("docker", failure, expected_cleanup=failure != "run")

    def test_failed_stop_requires_confirmation(self):
        for backend in ("local", "docker"):
            for shutdown in ("running", "gone"):
                with self.subTest(backend=backend, shutdown=shutdown):
                    self.exercise(backend, None, expected_cleanup=True, shutdown=shutdown)


if __name__ == "__main__":
    unittest.main()
