"""Start the example and run its independent client against the printed endpoint."""
from pathlib import Path
import subprocess
import sys
import tempfile

import grpc

ROOT = Path(__file__).resolve().parents[3]
BINDINGS = ROOT / 'zig-out/grpc-example'
sys.path[:0] = [str(ROOT / 'tests/support'), str(BINDINGS)]
import service_pb2
import service_pb2_grpc
from roxum_process import check_contract_markers, read_port, stop
from client import verify


def verify_limits(greeter):
    # Each request has a one-byte string tag and a two- or three-byte length.
    # Include the transition where the reply length grows to four bytes.
    for size in (1023, 1024):
        request = service_pb2.Greeting(name='a' * (size - 3))
        assert request.ByteSize() == size
        reply = greeter.Greet(request, timeout=5)
        assert reply.greeting == 'Hello ' + request.name and reply.ByteSize() == size + 6

    # Watch reads a finite body, so its 4096-byte limit includes the envelope.
    for size in (4095, 4096):
        request = service_pb2.Greeting(name='a' * (size - 5 - 3))
        assert request.ByteSize() + 5 == size
        replies = list(greeter.Watch(request, timeout=5))
        assert [reply.greeting for reply in replies] == [f'Hello {request.name} {i}' for i in range(3)]

    limit = 2 * 1024 * 1024
    for size in (limit - 3, limit - 2, limit - 1, limit):
        request = service_pb2.Greeting(name='a' * (size - 4))
        assert request.ByteSize() == size
        reply, = greeter.Converse(iter([request]), timeout=10)
        assert reply.greeting == 'Hello ' + request.name
        assert reply.ByteSize() == size + (6 if size < limit - 2 else 7)

    # One byte past each input limit. The HTTP/2 host resets the oversized
    # finite Watch request before the integration can return a gRPC status.
    for length, call, code in (
        (1022, lambda req: greeter.Greet(req, timeout=5), grpc.StatusCode.RESOURCE_EXHAUSTED),
        (4089, lambda req: list(greeter.Watch(req, timeout=5)), grpc.StatusCode.CANCELLED),
        (limit - 3, lambda req: list(greeter.Converse(iter([req]), timeout=10)), grpc.StatusCode.RESOURCE_EXHAUSTED),
    ):
        try:
            call(service_pb2.Greeting(name='a' * length))
        except grpc.RpcError as error:
            assert error.code() == code, error
        else:
            raise AssertionError(f'accepted an oversized request with {length} name bytes')


def run(errors):
    process = subprocess.Popen([sys.argv[1]], stdout=subprocess.PIPE, stderr=errors, text=True, start_new_session=True)
    try:
        port = read_port(process)
        target = f'127.0.0.1:{port}'
        verify(target, BINDINGS)
        with grpc.insecure_channel(target, options=(('grpc.enable_retries', 0), ('grpc.enable_http_proxy', 0))) as channel:
            verify_limits(service_pb2_grpc.GreeterStub(channel))
    finally:
        status = stop(process)
        process.stdout.close()
    assert status == 0


def main():
    with tempfile.TemporaryFile(mode="w+") as errors:
        try:
            run(errors)
            errors.seek(0)
            # Seven example calls, eight successful limits and two gRPC
            # rejections. The finite body reset abandons its request.
            check_contract_markers(errors.read(), 7 + 8 + 2)
        finally:
            errors.seek(0)
            sys.stderr.write(errors.read())

    print('PASS generated greetings across all four RPC forms')


if __name__ == '__main__':
    main()
