"""Read the listener address once the supervisor reports readiness."""
import os

from roxum_process import PORT_TIMEOUT_SECONDS, read_port, read_stdout_line


def read_address(process, path, timeout=PORT_TIMEOUT_SECONDS):
    if not path:
        return ('127.0.0.1', read_port(process, timeout))
    endpoint = read_stdout_line(process, timeout, 'Unix endpoint').strip()
    if endpoint != os.fsencode(f'unix:{path}'):
        raise RuntimeError(f'unexpected Unix endpoint: {endpoint!r}')
    return path
