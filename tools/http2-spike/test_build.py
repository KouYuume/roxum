"""Check cache recovery for the spike's pinned nghttp2 source archive."""
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import build


class VerifiedArchive(unittest.TestCase):
    def test_retries_after_a_bad_download(self):
        data = b'expected archive'
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(build, 'SHA256', hashlib.sha256(data).hexdigest()), \
                patch.object(build.urllib.request, 'urlopen', side_effect=[io.BytesIO(b'truncated'), io.BytesIO(data)]) as fetch:
            archive = Path(directory) / 'nghttp2.tar.xz'
            with self.assertRaisesRegex(SystemExit, 'digest mismatch'):
                build.verified_archive(archive)
            self.assertFalse(archive.exists())
            self.assertEqual(build.verified_archive(archive), data)
            self.assertEqual(archive.read_bytes(), data)
            self.assertEqual(build.verified_archive(archive), data)
            self.assertEqual(fetch.call_count, 2)

    def test_extracts_verified_bytes_after_cache_eviction(self):
        payload = b'library source'
        archive_data = io.BytesIO()
        with tarfile.open(fileobj=archive_data, mode='w:xz') as tar:
            entry = tarfile.TarInfo(f'nghttp2-{build.VERSION}/lib/source.c')
            entry.size = len(payload)
            tar.addfile(entry, io.BytesIO(payload))
        data = archive_data.getvalue()
        read_bytes = Path.read_bytes
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            archive = out / f'nghttp2-{build.VERSION}.tar.xz'
            archive.write_bytes(data)

            def read_then_evict(path):
                contents = read_bytes(path)
                if path == archive:
                    path.unlink()
                return contents

            with patch.object(Path, 'read_bytes', read_then_evict), \
                    patch.object(build, 'SHA256', hashlib.sha256(data).hexdigest()), \
                    patch.object(build.urllib.request, 'urlopen', side_effect=AssertionError('unexpected download')):
                source = build.prepare_source(out)
            self.assertEqual((source / 'lib/source.c').read_bytes(), payload)

    def test_replaces_stale_cache_after_verification(self):
        data = b'expected archive'
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(build, 'SHA256', hashlib.sha256(data).hexdigest()), \
                patch.object(build.urllib.request, 'urlopen', return_value=io.BytesIO(data)):
            archive = Path(directory) / 'nghttp2.tar.xz'
            archive.write_bytes(b'old partial download')
            self.assertEqual(build.verified_archive(archive), data)
            self.assertEqual(archive.read_bytes(), data)


if __name__ == '__main__':
    unittest.main()
