"""Check the archive integrity boundary without installing or executing tools."""
import hashlib
import importlib.util
import io
from pathlib import Path
import platform
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('protoc_setup', ROOT / 'tools/protoc-gen-roc/setup.py')
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class ArchiveIntegrity(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dest = Path(directory.name)
        self.archive = self.dest / 'protoc-33.5-test.zip'
        self.binary = self.dest / 'bin/protoc'
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as source:
            source.writestr('bin/protoc', b'test compiler')
        self.data = buffer.getvalue()
        pin = ('test', hashlib.sha256(self.data).hexdigest())
        target = (platform.system(), platform.machine())
        for p in (patch.object(setup, 'DEST', self.dest), patch.dict(setup.ARCHIVES, {target: pin})):
            p.start()
            self.addCleanup(p.stop)

    def test_extracts_verified_bytes_after_cache_eviction(self):
        self.archive.write_bytes(self.data)
        read_bytes = Path.read_bytes

        def read_then_evict(path):
            data = read_bytes(path)
            if path == self.archive:
                path.unlink()
            return data

        with patch.object(Path, 'read_bytes', read_then_evict), \
                patch.object(setup.urllib.request, 'urlopen', side_effect=AssertionError('unexpected download')), \
                patch.object(setup.venv, 'create'), patch.object(setup.subprocess, 'run'):
            setup.main()
        self.assertEqual(self.binary.read_bytes(), b'test compiler')

    def test_reinstall_preserves_open_compiler(self):
        self.archive.write_bytes(self.data)
        self.binary.parent.mkdir()
        self.binary.write_bytes(b'previous compiler')
        with self.binary.open('rb') as previous, patch.object(setup.venv, 'create'), \
                patch.object(setup.subprocess, 'run'):
            setup.main()
            self.assertEqual(previous.read(), b'previous compiler')
        self.assertEqual(self.binary.read_bytes(), b'test compiler')
        self.assertEqual(self.binary.stat().st_mode & 0o777, 0o755)

    def test_failed_write_keeps_installed_compiler(self):
        self.archive.write_bytes(self.data)
        self.binary.parent.mkdir()
        self.binary.write_bytes(b'previous compiler')

        def partial_write(path, data):
            with path.open('wb') as output:
                output.write(data[:1])
            raise OSError('write interrupted')

        with patch.object(Path, 'write_bytes', partial_write), self.assertRaisesRegex(OSError, 'write interrupted'):
            setup.main()
        self.assertEqual(self.binary.read_bytes(), b'previous compiler')
        self.assertEqual(list(self.binary.parent.iterdir()), [self.binary])

    def test_failed_chmod_keeps_installed_compiler(self):
        self.archive.write_bytes(self.data)
        self.binary.parent.mkdir()
        self.binary.write_bytes(b'previous compiler')
        with patch.object(Path, 'chmod', side_effect=PermissionError('chmod denied')), \
                self.assertRaisesRegex(PermissionError, 'chmod denied'):
            setup.main()
        self.assertEqual(self.binary.read_bytes(), b'previous compiler')
        self.assertEqual(list(self.binary.parent.iterdir()), [self.binary])

    def test_rejects_wrong_download_before_installation(self):
        with patch.object(setup.urllib.request, 'urlopen', return_value=io.BytesIO(b'wrong archive')), \
                self.assertRaisesRegex(RuntimeError, 'protoc archive hash mismatch'):
            setup.main()
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.binary.exists())


if __name__ == '__main__':
    unittest.main()
