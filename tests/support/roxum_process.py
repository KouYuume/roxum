"""Helpers for tests that start a roxum server process.

A server prints its port on stdout once every worker is ready. Reading that
line, and stopping the server afterwards, must not hang a test run when the
server fails: a test should report the failure and leave no process behind.
"""
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import http.client
import os
import re
import select
import signal
import subprocess
import sys
import time

PORT_TIMEOUT_SECONDS = 30
STOP_TIMEOUT_SECONDS = 6


def read_live_log(log):
    """Snapshot stderr without moving the file offset shared with the writer."""
    fd = log.fileno()
    return os.pread(fd, os.fstat(fd).st_size, 0).decode(errors="replace")


def read_pipe_line(pipe, timeout, description):
    """Read through the newline or EOF before one deadline, leaving later bytes in the pipe."""
    deadline = time.monotonic() + timeout
    fd = pipe.fileno()
    line = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            break
        byte = os.read(fd, 1)
        line.extend(byte)
        if not byte or byte == b"\n":
            if time.monotonic() >= deadline:
                break
            return bytes(line)
    raise RuntimeError(f"server printed no {description} within {timeout} s")


def check_stream(label, actual, expected):
    if actual != expected:
        raise RuntimeError(f"{label}: expected {expected!r}, got {actual!r}")


class DrainResponse(http.client.HTTPResponse):
    def _get_chunk_left(self):
        # CPython normally discards two bytes without checking their value.
        if self.chunk_left == 0:
            check_stream("chunk data terminator", self.fp.read(2), b"\r\n")
            self.chunk_left = None
        return super()._get_chunk_left()

    def _read_next_chunk_size(self):
        # The fixture sends plain hexadecimal sizes without extensions.
        line = self.fp.readline(64)
        if not re.fullmatch(rb"[0-9a-fA-F]+\r\n", line):
            raise RuntimeError(f"invalid chunk size line: {line!r}")
        return int(line, 16)

    def _read_and_discard_trailer(self):
        # CPython tolerates EOF after the zero chunk. These streams have no
        # trailers, so the complete empty trailer section is mandatory.
        check_stream("chunked terminator", self.fp.readline(3), b"\r\n")


class DrainConnection(http.client.HTTPConnection):
    response_class = DrainResponse

    def stream(self, path, headers=None):
        self.request("GET", path, headers=headers or {})
        response = self.getresponse()
        check_stream(f"{path}: status", response.status, 200)
        check_stream(f"{path}: transfer encoding", response.headers.get_all("Transfer-Encoding"), ["chunked"])
        check_stream(f"{path}: content length", response.getheader("Content-Length"), None)
        return response


def drain_streams(events, signal_drain, stop_server):
    """Read through any buffered chunks before signalling, then require a clean end."""
    with ThreadPoolExecutor(max_workers=len(events)) as readers:
        pending = {readers.submit(response.read): path for path, response in events}
        try:
            done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            if done:
                raise RuntimeError(f"{pending[next(iter(done))]} ended before drain")
            deadline = time.monotonic() + 1
            signal_drain()
            remaining = {}
            for future, path in pending.items():
                remaining[path] = future.result(timeout=max(0, deadline - time.monotonic()))
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{path}: did not end within 1 s of the drain signal")
            return remaining
        except BaseException:
            # Stop producers before the executor joins blocked readers.
            stop_server()
            raise


def check_keep_alive(connection, original, response):
    # HTTPConnection can silently reconnect on the next request.
    if original is None or connection.sock is not original or response.will_close:
        raise RuntimeError("expected the original keep-alive connection")


def check_contract_markers(output, requests, *, tracking=None):
    verify_marker_count(lambda: output, requests, wait=False, tracking=tracking)


def await_contract_markers(log, requests):
    """Check completed work before starting the fixture's cancellation cases."""
    verify_marker_count(lambda: read_live_log(log), requests, wait=True)


def verify_marker_count(read_output, requests, *, wait, tracking=None):
    if tracking is None:
        tracking = os.environ.get("ROXUM_CONTRACT_ALLOC") == "1"
    expected = requests if tracking else 0
    deadline = time.monotonic() + 5
    while True:
        output = read_output()
        markers = output.splitlines().count("roxum-contract-request-ok")
        if wait and time.monotonic() >= deadline:
            raise RuntimeError(f"allocator marker deadline expired after 5 s (expected {expected}, found {markers})")
        if markers == expected:
            return
        if not wait or markers > expected:
            raise RuntimeError(f"expected {expected} allocator markers, found {markers}")
        time.sleep(0.01)


def expect_contract_marker(server):
    """The tracking host reports when allocations return to baseline after each request."""
    line = read_pipe_line(server.stderr, 5, "allocator baseline marker")
    if line != b"roxum-contract-request-ok\n":
        raise RuntimeError(f"unexpected allocator output: {line!r}")


def read_stdout_line(process, timeout, description):
    return read_pipe_line(process.stdout, timeout, description).removesuffix(b"\n")


def read_port(process, timeout=PORT_TIMEOUT_SECONDS):
    """Read the initial port line from the server's stdout pipe within one deadline."""
    line = read_stdout_line(process, timeout, "port").strip()
    if not line:
        raise RuntimeError(f"server exited before printing a port (status {process.poll()})")
    return int(line)


def signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    return True


def stop(process, timeout=STOP_TIMEOUT_SECONDS, *, signalled=False):
    """Wait for the entire server session's process group within one deadline."""
    deadline = time.monotonic() + timeout
    if process.poll() is None:
        if not signalled:
            signal_group(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            signal_group(process.pid, signal.SIGKILL)
            process.wait(timeout=timeout)
            raise RuntimeError(f"server did not stop within {timeout} s of shutdown")
    # A supervisor may exit before its workers. An already exited leader
    # cannot confirm that workers released the listener or other resources.
    while signal_group(process.pid, 0):
        if time.monotonic() >= deadline:
            signal_group(process.pid, signal.SIGKILL)
            raise RuntimeError(f"server workers did not stop within {timeout} s")
        time.sleep(0.01)
    return process.returncode


@contextmanager
def expect_clean_shutdown(server):
    """Always stop the server. Report a bad exit only after successful checks."""
    try:
        yield
    except BaseException as failure:
        try:
            stop(server)
        except Exception as cleanup:
            raise failure from cleanup
        raise
    status = stop(server)
    if status != 0:
        raise RuntimeError(f"server shutdown returned {status}")


@contextmanager
def expect_marker_shutdown(server):
    """Every expected marker was consumed during the test. Reject leftovers."""
    with expect_clean_shutdown(server):
        yield
    check_contract_markers(server.stderr.read(), 0)


@contextmanager
def concurrent_probe(probe, done):
    """Propagate errors from a background probe before evaluating its samples."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(probe)
        try:
            yield
        finally:
            done.set()
        result.result()


def resident_kib(pid):
    """A missing RSS observation cannot establish bounded memory use."""
    output = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True)
    if not output.strip().isdigit() or int(output) <= 0:
        raise RuntimeError(f"invalid RSS for worker {pid}: {output!r}")
    return int(output)


def children(parent):
    """The process IDs whose parent is `parent`."""
    output = subprocess.run(
        ["ps", "-axo", "pid=,ppid="],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [int(pid) for pid, ppid in (line.split() for line in output.splitlines()) if int(ppid) == parent]


def cgroup_cpu_limit():
    """The cgroup v2 CPU limit in whole CPUs, rounded up, or None."""
    try:
        with open("/sys/fs/cgroup/cpu.max") as file:
            fields = file.read().split()
    except OSError:
        return None
    if len(fields) != 2 or fields[0] == "max":
        return None
    try:
        quota, period = int(fields[0]), int(fields[1])
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return -(-quota // period)


def expected_thread_count():
    """The number of threads `Server.Threads.Auto` runs: one per CPU the
    process may run on (1 to 256). On Linux the host counts the CPUs in its
    affinity mask, which can be fewer than `os.cpu_count()` in a container,
    and a cgroup CPU limit lowers the count further."""
    if hasattr(os, "sched_getaffinity"):
        cpus = len(os.sched_getaffinity(0))
    else:
        cpus = os.cpu_count() or 1
    limit = cgroup_cpu_limit() if sys.platform.startswith("linux") else None
    if limit is not None:
        cpus = min(cpus, limit)
    return min(max(cpus, 1), 256)


def ready_workers(server):
    """The server's worker process IDs. Call it after `read_port`: the
    supervisor prints the port only once every worker is ready, so no worker
    is still starting. Raises when the server has exited or runs no worker."""
    if server.poll() is not None:
        raise RuntimeError(f"server exited after printing its port (status {server.returncode})")
    workers = children(server.pid)
    if not workers:
        raise RuntimeError("server runs no worker")
    return workers
