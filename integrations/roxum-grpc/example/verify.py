"""Start the example and run its independent client against the printed endpoint."""
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'tests/support'))
from roxum_process import check_contract_markers, read_port, stop
from client import verify


def run(errors):
    process = subprocess.Popen([sys.argv[1]], stdout=subprocess.PIPE, stderr=errors, text=True, start_new_session=True)
    try:
        port = read_port(process)
        verify(f'127.0.0.1:{port}', Path(__file__).resolve().parents[3] / 'zig-out/grpc-example')
    finally:
        status = stop(process)
        process.stdout.close()
    assert status == 0


def main():
    with tempfile.TemporaryFile(mode="w+") as errors:
        try:
            run(errors)
            errors.seek(0)
            # Three Greet calls, Watch, two CountGreetings and Converse.
            check_contract_markers(errors.read(), 7)
        finally:
            errors.seek(0)
            sys.stderr.write(errors.read())

    print('PASS generated greetings across all four RPC forms')


if __name__ == '__main__':
    main()
