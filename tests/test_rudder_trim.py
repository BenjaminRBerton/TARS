"""Trim failure-containment tests; no aircraft or native bus required."""
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.modules.setdefault('ingescape', Mock())
from Core import rudder_trim_agent as trim


class TrimTests(unittest.TestCase):
    def setUp(self):
        self.bus = Mock()
        self.enterContext(patch.object(trim, 'igs', self.bus))
        self.enterContext(patch.object(trim, 'LOOP_INTERVAL', 0.005))
        self.agent = trim.RudderTrimAgent()
        self.agent.slip = 2.0
        self.addCleanup(self.agent.shutdown)

    def heartbeat(self):
        self.agent.on_heartbeat(None, None, None, None, None)

    def wait_for(self, condition):
        deadline = time.monotonic() + 2
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(condition())

    def test_start_requires_fresh_heartbeat(self):
        self.assertFalse(self.agent._launch_trim_thread())
        self.heartbeat()
        self.agent._last_heartbeat -= trim.HEARTBEAT_TIMEOUT
        self.assertFalse(self.agent._launch_trim_thread())
        self.bus.output_set_double.assert_not_called()

    def test_concurrent_starts_create_only_one_worker(self):
        self.heartbeat()
        gate = threading.Event()
        entered = Mock()
        def worker(stop):
            entered()
            gate.wait(2)
        with patch.object(self.agent, '_trim_loop', side_effect=worker):
            try:
                callers = [threading.Thread(target=self.agent._launch_trim_thread) for _ in range(8)]
                for caller in callers:
                    caller.start()
                for caller in callers:
                    caller.join(1)
                self.wait_for(lambda: entered.called)
                self.assertEqual(entered.call_count, 1)
            finally:
                gate.set()
                self.agent._stop_trim_thread()

    def test_join_timeout_keeps_worker_and_cancellation(self):
        self.heartbeat()
        stuck = Mock()
        stuck.is_alive.return_value = True
        self.agent._trim_thread = stuck
        stop = self.agent._stop_event
        self.assertFalse(self.agent._stop_trim_thread())
        self.assertIs(self.agent._trim_thread, stuck)
        self.assertFalse(self.agent._launch_trim_thread())
        self.assertTrue(stop.is_set())
        self.assertIs(self.agent._stop_event, stop)
        stuck.is_alive.return_value = False

    def test_stop_callback_does_not_join(self):
        worker = Mock()
        self.agent._trim_thread = worker
        self.agent.on_stop_trim(None, None, None, None, None)
        worker.join.assert_not_called()
        self.assertTrue(self.agent._stop_event.is_set())
        worker.is_alive.return_value = False

    def test_timeout_stops_outputs_and_recovery_requires_new_start(self):
        self.heartbeat()
        self.assertTrue(self.agent._launch_trim_thread())
        self.wait_for(lambda: self.bus.output_set_double.called)
        with self.agent._lifecycle_lock:
            self.agent._last_heartbeat -= trim.HEARTBEAT_TIMEOUT
        old_thread = self.agent._trim_thread
        old_thread.join(1)
        self.assertFalse(old_thread.is_alive())
        self.assertIn('CONNECTION LOST', self.bus.output_set_string.call_args.args[1])
        count = self.bus.output_set_double.call_count
        self.heartbeat()
        self.assertIs(self.agent._trim_thread, old_thread)
        self.assertEqual(self.bus.output_set_double.call_count, count)
        old_stop = self.agent._stop_event
        self.assertTrue(self.agent._launch_trim_thread())
        self.assertIsNot(self.agent._stop_event, old_stop)
        self.assertTrue(old_stop.is_set())
        self.wait_for(lambda: self.bus.output_set_double.call_count > count)

    def test_returning_heartbeat_latches_gap_before_worker_checks(self):
        self.heartbeat()
        worker = Mock()
        worker.is_alive.return_value = True
        self.agent._trim_thread = worker
        self.agent._last_heartbeat -= trim.HEARTBEAT_TIMEOUT
        self.heartbeat()
        self.assertTrue(self.agent._heartbeat_lost)
        self.assertTrue(self.agent._stop_event.is_set())
        self.assertFalse(self.agent._can_adjust(self.agent._stop_event))
        worker.is_alive.return_value = False

    def test_shutdown_prevents_future_starts(self):
        self.heartbeat()
        self.agent.shutdown()
        self.assertFalse(self.agent._launch_trim_thread())


if __name__ == '__main__':
    unittest.main()
