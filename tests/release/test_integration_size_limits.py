"""Check the packager's limits against a real bundle from the release build."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from protobuf_distribution import release_helpers as packager


class IntegrationSizeLimits(unittest.TestCase):
    def test_release_bundle_limits(self):
        release = json.loads((packager.OUTPUT / "release.json").read_text())
        contract = json.loads((ROOT / "integrations/compatibility.json").read_text())
        name = "roxum-sse"
        entry = next(item for item in contract["integrations"] if item["name"] == name)
        released = next(item for item in release["integrations"] if item["name"] == name)
        size = released["unpacked_bytes"]
        platform = release["platform"]
        roc = packager.roc_compiler()
        cases = (
            (size + 0.5, "max_unpacked_bytes must be a positive integer"),
            (True, "max_unpacked_bytes must be a positive integer"),
            (size - 1, f"{size} bytes uncompressed, over {size - 1}"),
            (size, None),
            (size + 1, None),
        )
        with tempfile.TemporaryDirectory() as temporary:
            env = packager.warm_cache(Path(temporary), packager.OUTPUT / platform["file"], roc)
            for limit, error in cases:
                with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                    staging = Path(directory)
                    output = staging / "out"
                    output.mkdir()
                    previous = output / "previous.tar.zst"
                    previous.write_bytes(b"previous bundle")
                    args = ({**entry, "max_unpacked_bytes": limit}, ROOT / entry["package_root"],
                            staging, output, platform["url"], roc, env)
                    if error is None:
                        filename, measured = packager.build_integration_bundle(*args)
                        self.assertEqual((filename, measured), (released["file"], size))
                        self.assertTrue((output / filename).is_file())
                    else:
                        stderr = io.StringIO()
                        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
                            packager.build_integration_bundle(*args)
                        self.assertEqual(failure.exception.code, 1)
                        self.assertIn(error, stderr.getvalue())
                        self.assertEqual(list(output.iterdir()), [previous])
                    self.assertEqual(previous.read_bytes(), b"previous bundle")


if __name__ == "__main__":
    unittest.main()
