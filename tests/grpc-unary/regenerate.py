"""Generate both implementations and detect drift in the committed Roc fixture."""
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests/support'))
from generated_fixture import sync_modules

FIXTURE = ROOT / 'tests/grpc-unary'
TOOLS = ROOT / 'zig-out/protobuf-codegen'


def main():
    with tempfile.TemporaryDirectory() as directory:
        output = pathlib.Path(directory)
        subprocess.run([str(TOOLS / 'bin/protoc'), '-I', str(FIXTURE),
                        '--plugin=protoc-gen-roc=' + str(ROOT / 'tools/protoc-gen-roc/protoc-gen-roc'),
                        '--roc_out=wire=../../../libraries/roc-protobuf/package/main.roc,grpc=../../../integrations/roxum-grpc/package/main.roc,pf=../../../platform/main.roc:' + directory,
                        '--python_out=' + str(TOOLS), str(FIXTURE / 'service.proto')], check=True)
        sync_modules(output, FIXTURE / 'generated', write='--write' in sys.argv)
    print('PASS reproducible Unary service generation')


if __name__ == '__main__':
    main()
