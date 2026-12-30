"""Check the packager's limits against a real bundle from the release build."""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from protobuf_distribution import release_helpers as packager


class IntegrationSizeLimits(unittest.TestCase):
    def test_verify_with_only_selected_compiler(self):
        # The release build selects Roc explicitly. No system tar or zstd is required.
        with tempfile.TemporaryDirectory() as empty_path, patch.dict(
                os.environ, {"ROC_BIN": packager.roc_compiler(), "PATH": empty_path}):
            runpy.run_path(str(ROOT / "tests/release/verify_metadata.py"))

    def test_wire_size_matches_extracted_bytes(self):
        original = Path.read_text
        size = json.loads((packager.OUTPUT / "protobuf.json").read_text())["wire"]["unpacked_bytes"]
        both = ("release.json", "protobuf.json")
        cases = [(both, value) for value in (-1, 0, size - 1, size + 1, float(size))]
        # Numeric equality between the manifests can mask a type mismatch.
        cases.extend(((name,), float(size)) for name in both)
        for files, declared in cases:
            def read(path, *args, **kwargs):
                text = original(path, *args, **kwargs)
                if path.name in files:
                    data = json.loads(text)
                    data.get("protobuf", data)["wire"]["unpacked_bytes"] = declared
                    return json.dumps(data)
                return text

            with self.subTest(files=files, size=declared), patch.object(Path, "read_text", read), self.assertRaises(AssertionError):
                runpy.run_path(str(ROOT / "tests/release/verify_metadata.py"))

    def test_manifest_integer_types(self):
        original = Path.read_text
        for name in ("release.json", "protobuf.json"):
            path = packager.OUTPUT / name
            for key in ("schema_version", "max_unpacked_bytes", "unpacked_bytes"):
                if key == "unpacked_bytes" and name != "release.json":
                    continue
                data = json.loads(original(path))
                target = data["integrations"][0] if key == "unpacked_bytes" else data.get("protobuf", data)
                target[key] = True if key == "schema_version" else float(target[key])

                def read(file, *args, **kwargs):
                    return json.dumps(data) if file.resolve() == path.resolve() else original(file, *args, **kwargs)

                with self.subTest(name=name, key=key), patch.object(Path, "read_text", read), self.assertRaises(AssertionError):
                    runpy.run_path(str(ROOT / "tests/release/verify_metadata.py"))

    def test_archive_identity(self):
        # Keep hashes, URLs and sizes self-consistent while changing the mapping.
        original = Path.read_text
        metadata = packager.OUTPUT / "release.json"
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                release = json.loads(metadata.read_text())
                entries = {item["name"]: item for item in release["integrations"]}
                left, right = entries["roxum-cors"], entries["roxum-cookie"]
                for key in ("file", "url", "sha256", "unpacked_bytes"):
                    left[key], right[key] = right[key], right[key] if duplicate else left[key]

                def read(path, *args, **kwargs):
                    if path.resolve() == metadata:
                        return json.dumps(release)
                    return original(path, *args, **kwargs)

                with patch.object(Path, "read_text", read), self.assertRaises(AssertionError):
                    runpy.run_path(str(ROOT / "tests/release/verify_metadata.py"))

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
