"""Exercise proxy source verification and extraction without building nginx."""
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import setup_proxy


class ProxyArchive(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dest = Path(temporary.name)
        name = f'nginx-{setup_proxy.VERSION}'
        self.archive = self.dest / (name + '.tar.gz')
        self.source = self.dest / name
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
            member = tarfile.TarInfo(name + '/objs/nginx')
            content = b'test proxy'
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
        self.data = buffer.getvalue()
        for change in (patch.object(setup_proxy, 'DEST', self.dest),
                       patch.object(setup_proxy, 'SHA256', hashlib.sha256(self.data).hexdigest()),
                       patch.object(setup_proxy.platform, 'system', return_value='Linux'),
                       patch.object(setup_proxy.subprocess, 'run')):
            change.start()
            self.addCleanup(change.stop)

    def test_cache_eviction_after_read(self):
        self.archive.write_bytes(self.data)
        read = Path.read_bytes

        def read_then_evict(path):
            data = read(path)
            if path == self.archive:
                path.unlink()
            return data

        with patch.object(Path, 'read_bytes', read_then_evict), \
                patch.object(setup_proxy.urllib.request, 'urlopen', side_effect=AssertionError('unexpected download')):
            setup_proxy.main()
        self.assertEqual((self.dest / 'nginx').read_bytes(), b'test proxy')

    def test_download_survives_cache_eviction_after_write(self):
        write = Path.write_bytes

        def write_then_evict(path, data):
            written = write(path, data)
            if path == self.archive:
                self.assertEqual(data, self.data)
                path.unlink()
            return written

        with patch.object(Path, 'write_bytes', write_then_evict), \
                patch.object(setup_proxy.urllib.request, 'urlopen', return_value=io.BytesIO(self.data)) as download:
            setup_proxy.main()
        download.assert_called_once()
        self.assertEqual((self.dest / 'nginx').read_bytes(), b'test proxy')

    def test_download_with_wrong_digest(self):
        with patch.object(setup_proxy.urllib.request, 'urlopen', return_value=io.BytesIO(b'wrong archive')), \
                self.assertRaisesRegex(RuntimeError, 'nginx archive hash mismatch'):
            setup_proxy.main()
        self.assertFalse(self.source.exists())
        self.assertFalse(self.archive.exists())


if __name__ == '__main__':
    unittest.main()
