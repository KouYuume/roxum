import unittest
from unittest.mock import Mock

from verify import read_through_final_chunk


class FinalChunkTests(unittest.TestCase):
    def test_eof_before_final_chunk(self):
        for prefix in ([], [b"1\r\nx\r\n"], [b"0\r\n\r"]):
            with self.subTest(prefix=prefix):
                client = Mock()
                client.recv.side_effect = [*prefix, b""]
                with self.assertRaisesRegex(RuntimeError, "closed before the final chunk"):
                    read_through_final_chunk(client)

    def test_split_final_chunk_leaves_connection_open(self):
        client = Mock()
        client.recv.side_effect = [b"1\r\nx\r\n0\r\n\r", b"\n"]
        read_through_final_chunk(client)


if __name__ == "__main__":
    unittest.main()
