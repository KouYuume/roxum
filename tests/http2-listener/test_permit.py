import unittest
from unittest.mock import patch

from permit import recovered


class PermitRecovery(unittest.TestCase):
    @patch("permit.time.monotonic")
    def test_final_observation_must_precede_deadline(self, now):
        for instant in (2.999, 3, 3.001):
            with self.subTest(instant=instant):
                now.return_value = instant
                if instant < 3:
                    self.assertTrue(recovered("200", b"42|h2|q", 3, b"q"))
                else:
                    with self.assertRaises(AssertionError):
                        recovered("200", b"42|h2|q", 3, b"q")

    @patch("permit.time.monotonic", return_value=0)
    def test_only_busy_can_be_retried(self, _now):
        self.assertFalse(recovered("429", b"busy", 3))
        for status, body in (("500", b"busy"), ("429", b""), ("200", b"42|h2|")):
            with self.subTest(status=status), self.assertRaises(AssertionError):
                recovered(status, body, 3, b"q")


if __name__ == "__main__":
    unittest.main()
