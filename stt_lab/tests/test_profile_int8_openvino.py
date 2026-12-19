"""Synthetic guard checks. No model loads, API calls, or production files."""
import unittest
from unittest.mock import Mock, patch

from tools import profile_int8_openvino as bench


class OfflineInt8GuardTests(unittest.TestCase):
    def test_guard_boundary_and_interrupt_reasons(self):
        self.assertIsNone(bench._stop_reason(4 * bench.GIB, 4352 * bench.MIB, False, False))
        self.assertEqual(bench._stop_reason(4 * bench.GIB - 1, 0, False, False), 'low_available_ram')
        self.assertEqual(bench._stop_reason(8 * bench.GIB, 4352 * bench.MIB + 1, False, False),
                         'process_memory_limit')
        self.assertEqual(bench._stop_reason(8 * bench.GIB, 0, True, False), 'worker_active')
        self.assertEqual(bench._stop_reason(8 * bench.GIB, 0, False, True), 'timeout')

    def test_never_launches_without_headroom_or_when_busy(self):
        with patch.object(bench.subprocess, 'Popen') as launch, patch.object(bench, '_available') as available:
            for ram, busy, reason in ((6, False, 'insufficient_initial_ram'), (8, True, 'worker_active')):
                available.return_value = ram * bench.GIB
                result = bench._run(None, None, 'encoder', float('inf'), Mock(return_value=busy))
                self.assertEqual(result['stopped'], reason)
            launch.assert_not_called()

    def test_no_watch_pid_needs_no_foreign_process_handle(self):
        with bench._activity_monitor(None) as busy:
            self.assertFalse(busy())


if __name__ == '__main__':
    unittest.main()
