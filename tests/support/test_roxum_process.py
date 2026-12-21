import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from roxum_process import expect_contract_marker


MARKER = b"roxum-contract-request-ok\n"


class ContractMarkerTests(unittest.TestCase):
    def server(self, output):
        reader, writer = os.pipe()
        pipe = os.fdopen(reader, "rb")
        self.addCleanup(pipe.close)
        with os.fdopen(writer, "wb") as stream:
            stream.write(output)
        return SimpleNamespace(stderr=pipe)

    def test_deadline_includes_the_newline(self):
        # Advance time during the last read, after the pipe became readable.
        read = os.read
        for elapsed in (4.999, 5, 5.001):
            server = self.server(MARKER)
            with self.subTest(elapsed=elapsed), patch("roxum_process.time.monotonic", return_value=0) as clock:
                def timed_read(fd, size):
                    data = read(fd, size)
                    clock.return_value = elapsed if data.endswith(b"\n") else 1
                    return data

                with patch("roxum_process.os.read", timed_read):
                    if elapsed < 5:
                        expect_contract_marker(server)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "within 5 s"):
                            expect_contract_marker(server)

    def test_one_marker_per_request(self):
        server = self.server(MARKER * 2)
        expect_contract_marker(server)
        expect_contract_marker(server)

    def test_eof_and_unexpected_output(self):
        for output in (b"", MARKER[:-1], b"other\n"):
            with self.subTest(output=output), self.assertRaisesRegex(RuntimeError, "unexpected allocator"):
                expect_contract_marker(self.server(output))


if __name__ == "__main__":
    unittest.main()
