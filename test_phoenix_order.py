"""Unit tests for phoenix_order Blitz expire_at calculation."""
from __future__ import annotations

import unittest

from phoenix_order import calculate_blitz_expire_at, calculate_turbo_expire_at


class TestPhoenixExpiry(unittest.TestCase):
    def test_blitz_exact_second(self) -> None:
        now_ms = 1_700_000_000_000
        self.assertEqual(calculate_blitz_expire_at(5, now_ms=now_ms), 1_700_000_005)
        self.assertEqual(calculate_blitz_expire_at(15, now_ms=now_ms), 1_700_000_015)

    def test_blitz_ceil_preserves_full_duration(self) -> None:
        # 999 ms into the second must ceil to next second so duration is never truncated to ~4.001s
        now_ms = 1_700_000_000_999
        exp = calculate_blitz_expire_at(5, now_ms=now_ms)
        self.assertEqual(exp, 1_700_000_006)
        self.assertGreaterEqual(exp - (now_ms / 1000.0), 5.0)

        exp15 = calculate_blitz_expire_at(15, now_ms=1_700_000_000_001)
        self.assertEqual(exp15, 1_700_000_016)
        self.assertGreaterEqual(exp15 - (1_700_000_000_001 / 1000.0), 15.0)

    def test_turbo_alignment_unchanged(self) -> None:
        self.assertEqual(calculate_turbo_expire_at(60, now_sec=1_700_000_040.0), 1_700_000_100)
        self.assertEqual(calculate_turbo_expire_at(60, now_sec=1_700_000_070.0), 1_700_000_160)


if __name__ == "__main__":
    unittest.main()
