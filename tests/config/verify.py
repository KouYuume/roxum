#!/usr/bin/env python3
"""Config: the compiled-in base with config/local.toml laid over it.

The app decodes its settings in init! from config/base.toml (compiled in)
and config/local.toml in the working directory, and reports them. A missing,
malformed, mistyped, or unknown-keyed override must stop the startup with a
message that names the key path but never the value.
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "support"))
from roxum_process import check_contract_markers, read_port, stop  # noqa: E402

# Appears only as a value in the override files; never in any output.
SENSITIVE = "value-9d2e4b"

BASE = """name=config-test
ratio=0.0012
database=localhost:5432
replicas=replica-a,replica-b
log=Info json=false
timeout=missing"""


def get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as response:
        return response.read().decode().strip()


def check(label, actual, expected):
    if actual != expected:
        raise RuntimeError(f"{label}: expected {expected!r}, got {actual!r}")


def serve(executable, directory, expected_config):
    with tempfile.TemporaryFile() as output:
        server = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE, stderr=output, text=True,
                                  start_new_session=True)
        try:
            port = read_port(server)
            check("merged settings", get(port, "/config"), expected_config)
            check("base settings", get(port, "/base"), BASE)
        finally:
            status = stop(server)
        output.seek(0)
        log = output.read().decode(errors="replace")
        if status != 0:
            raise RuntimeError(f"server exited with status {status}: {log}")
        check_contract_markers(log, 2)


def refuse(executable, directory, label, expected_message):
    result = subprocess.run([executable], cwd=directory, capture_output=True, text=True, timeout=30)
    if result.returncode == 0 or result.stdout.strip():
        raise RuntimeError(f"{label}: the server started (status {result.returncode})")
    if expected_message not in result.stderr:
        raise RuntimeError(f"{label}: expected {expected_message!r} in {result.stderr!r}")
    if SENSITIVE in result.stderr:
        raise RuntimeError(f"{label}: a value appeared in the startup error")


def main(executable, aligned_model):
    with tempfile.TemporaryDirectory() as directory:
        config = pathlib.Path(directory) / "config"
        local = config / "local.toml"

        # A failed init-only run must fail the invoking test and emit no readiness line.
        result = subprocess.run([executable, "--check-init"], cwd=directory, capture_output=True, text=True, timeout=10)
        check("init-only exit status", result.returncode, 1)
        check("init-only stdout", result.stdout, "")
        if "config/local.toml not found" not in result.stderr:
            raise RuntimeError(f"missing init-only startup diagnostic: {result.stderr!r}")

        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as closed_pipe:
            result = subprocess.run([executable, "--debug", "--check-init"], cwd=directory,
                                    stderr=closed_pipe, stdout=subprocess.PIPE, timeout=10)
            check("init-only exit status with closed diagnostic pipe", result.returncode, 1)

        refuse(executable, directory, "no config directory", "config/local.toml not found")
        config.mkdir()
        refuse(executable, directory, "no override file", "config/local.toml not found")

        # An empty override keeps the base.
        local.write_text("")
        # Cover nested references and a scalar with stricter alignment than a pointer.
        for app in (executable, aligned_model):
            subprocess.run([app, "--check-init"], cwd=directory, check=True, timeout=10)
        serve(executable, directory, BASE)

        # Roc hands the model to the host before the host validates this endpoint.
        local.write_text('[listen]\npath = ""\n')
        for app in (executable, aligned_model):
            rejected = subprocess.run([app, "--check-init"], cwd=directory,
                                      capture_output=True, text=True, timeout=10)
            check("post-transfer rejection status", rejected.returncode, 1)
            check("post-transfer rejection stdout", rejected.stdout, "")
            if "InvalidUnixPath" not in rejected.stderr:
                raise RuntimeError(f"unexpected post-transfer rejection: {rejected.stderr!r}")

        # The exponent sign occupies the same position as the first date separator
        # in both the fractional base value and the integer mantissa override.
        # Tables merge key by key; an array replaces the base array.
        local.write_text(
            '# production\n'
            'ratio = 123e-3\n'
            'timeout_seconds = 30\n'
            '[database]\n'
            'host = "db.internal"\n'
            'replicas = ["replica-c"]\n'
            '[log]\n'
            'level = "debug"\n'
            'json = true\n')
        serve(executable, directory, "\n".join([
            "name=config-test",
            "ratio=0.123",
            "database=db.internal:5432",
            "replicas=replica-c",
            "log=Debug json=true",
            "timeout=30",
        ]))

        # Adjacent F32 values at 2**53 are 2**30 apart. The tie rounds to
        # the even significand, but one integer beyond it must round up
        # in magnitude even though conversion through F64 loses that step.
        midpoint = 2**53 + 2**29
        for sign, sign_bit in ((1, 0), (-1, 0x80000000)):
            for offset, bits in ((-1, 0x5A000000), (0, 0x5A000000), (1, 0x5A000001)):
                weight = sign * (midpoint + offset)
                local.write_text(f"weight = {weight}\n")
                serve(executable, directory, f"{BASE}\nweight_bits={sign_bit | bits}")

        for weight in ("3.4028234e38", "3.4028235e38", "inf", "-inf"):
            local.write_text(f"weight = {weight}\n")
            subprocess.run([executable, "--check-init"], cwd=directory, check=True, timeout=10)

        failures = [
            ("misplaced leap second", "name = 2026-01-15T12:34:60Z", "config/local.toml: line 1: invalid date-time"),
            ("positive F32 overflow", "weight = 3.4028236e38", "config: weight: number outside F32 range"),
            ("negative F32 overflow", "weight = -3.4028236e38", "config: weight: number outside F32 range"),
            ("unknown key", f'[database]\nhots = "{SENSITIVE}"\n', "config: database.hots: unknown key"),
            ("wrong type", f'[database]\nport = "{SENSITIVE}"\n', "config: database.port: expected an integer, found a string"),
            ("out of range", "[database]\nport = 70000\n", "config: database.port: the integer does not fit in U16"),
            ("unknown variant", f'[log]\nlevel = "{SENSITIVE}"\n', "config: log.level: unknown variant"),
            ("tag name as written in Roc", '[log]\nlevel = "Debug"\n', "config: log.level: unknown variant"),
            ("syntax", f'[database]\nhost = "{SENSITIVE}\n', "config/local.toml: line 2: control character or newline in a string"),
            ("duplicate key", "[log]\njson = true\njson = false\n", "config/local.toml: line 3: key json is defined twice"),
        ]
        for literal in ("+0x50", "-0o10", "+0b1"):
            failures.append((f"signed non-decimal {literal}", f"timeout_seconds = {literal}\n",
                             "config/local.toml: line 1: a sign is not allowed in a non-decimal integer"))
        for label, text, message in failures:
            local.write_text(text)
            refuse(executable, directory, label, message)

        local.write_bytes(b"name = \"\xff\"\n")
        refuse(executable, directory, "not UTF-8", "config/local.toml is not UTF-8")

        local.unlink()
        local.mkdir()
        refuse(executable, directory, "directory", "config/local.toml cannot be read")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
