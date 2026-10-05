"""Reset regression tests without hardware, audio devices, or an Ingescape bus."""
import contextlib
import io
import json
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

# These tests run in a separate unittest process with no bus/audio dependencies.
for name in ('ingescape', 'sounddevice', 'soundfile'):
    sys.modules.setdefault(name, Mock())
from Core.agent import TarsAgent, ApprovalStatus
from Core.fsm import State, Transition
from Core.fsm_worker import FSMWorker


class ResetTests(unittest.TestCase):
    def setUp(self):
        self.outputs = {}
        self.writes = []
        self.bus = Mock()
        def write(name, value):
            self.outputs[name] = value
            self.writes.append((name, value))
        for method in ('output_set_string', 'output_set_int', 'output_set_double', 'output_set_bool'):
            getattr(self.bus, method).side_effect = write
        self.enterContext(patch('Core.agent.igs', self.bus))
        self.enterContext(patch('Core.fsm_worker.igs', self.bus))
        self.enterContext(patch('Core.agent.sd', Mock()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.agent = TarsAgent()
        self.agent.countdown_completion_event = threading.Event()
        self.agent.tts_completion_event = threading.Event()
        self.thread = None

    def tearDown(self):
        if self.thread is not None:
            self.agent.fsm_worker.stop()
            self.thread.join(2)
            self.assertFalse(self.thread.is_alive())

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(condition())

    def start_worker(self, action, delay=0):
        agent = self.agent
        state = State('TEST', '', '', '', 'Action', 'RUN', delay_before_action=delay)
        agent.fsm.transitions = [Transition(agent.fsm.current_state, state, agent.is_started, action)]
        agent.fsm_worker = FSMWorker(agent)
        agent.is_on_off[0] = True
        self.thread = threading.Thread(target=agent.fsm_worker.run, daemon=True)
        self.thread.start()

    def request_and_wait(self):
        old_fsm = self.agent.fsm
        self.agent.impulsion_input_callback(None, 'Reset', None, None, self.agent.agent)
        self.wait_for(lambda: self.agent.fsm is not old_fsm and not self.agent._reset_requested.is_set())
        self.assert_idle()

    def assert_idle(self):
        self.assertEqual(self.agent.fsm.current_state.procedure, 'IDLE')
        self.assertEqual(self.outputs['current_task_object'], 'Idle')
        self.assertEqual(self.outputs['current_task_value'], 'Waiting')
        self.assertEqual(json.loads(self.outputs['current_state'])['procedure'], 'IDLE')
        self.assertFalse(self.agent.is_on_off[0])
        self.assertNotIn(('current_task_object', ''), self.writes)
        self.assertNotIn(('current_task_value', ''), self.writes)

    def test_restores_constructor_defaults_and_removes_dynamic_memory(self):
        agent = self.agent
        echo = agent.agent
        event = agent.tts_completion_event
        agent.task_acked[0] = True
        agent.follow_vectors_status[0] = ApprovalStatus.APPROVED
        agent.popup_active = True
        agent._wind_edit_opened = True
        agent._wind_dir = 12
        agent.failure_type = 'winds'
        agent.TARS_RELIABLE = False
        agent.RUNWAY_NUMBER = '06L'
        agent.session_only_cache = {'old': True}
        echo.session_only_cache = 42
        echo.airspeed_i = 140
        agent.fsm.state_history.append(agent.fsm.current_state)
        agent.fsm.dev_mode = True
        agent.fsm.transitions[0].action_performed = True
        agent.states[('IDLE', 'Idle', 'WAITING')].autonomy_role = 'performer'
        agent.reset_agent()
        self.assert_idle()
        self.assertIs(agent.agent, echo)  # Ingescape callback userdata remains valid.
        self.assertIs(agent.tts_completion_event, event)
        self.assertTrue(event.is_set())
        self.assertIsNone(echo.airspeed_i)
        self.assertFalse(hasattr(echo, 'session_only_cache'))
        self.assertFalse(hasattr(agent, 'session_only_cache'))
        fresh = TarsAgent()
        for name, value in fresh.__dict__.items():
            if isinstance(value, (str, bool, int, float, list)) and name != '_session_threads':
                self.assertEqual(getattr(agent, name), value, name)
        self.assertEqual(agent.fsm.state_history, [])
        self.assertFalse(agent.fsm.dev_mode)
        self.assertTrue(all(not t.action_performed for t in agent.fsm.transitions))
        self.assertIsNone(agent.fsm.current_state.autonomy_role)

    def test_reset_during_countdown_never_executes_old_action(self):
        action = Mock()
        self.start_worker(action, delay=30)
        self.wait_for(lambda: self.agent.fsm.current_state.procedure == 'TEST')
        self.request_and_wait()
        time.sleep(0.1)
        action.assert_not_called()
        self.assertTrue(self.thread.is_alive())

    def test_reset_unwinds_action_and_stops_background_work(self):
        entered = threading.Event()
        stale_action = Mock()
        stale_background = Mock()
        def background():
            self.agent._sleep(30)
            stale_background()
        old_thread = self.agent._start_session_thread(background)
        def action():
            entered.set()
            self.agent._sleep(30)
            stale_action()
        self.start_worker(action)
        self.assertTrue(entered.wait(2))
        self.agent.fsm_worker.force_override = True
        self.agent.fsm_worker.override_in_progress = True
        self.request_and_wait()
        stale_action.assert_not_called()
        stale_background.assert_not_called()
        self.assertFalse(old_thread.is_alive())
        self.assertFalse(self.agent.fsm_worker.force_override)
        self.assertFalse(self.agent.fsm_worker.override_in_progress)
        # The replacement FSM is usable, and the existing worker follows it.
        ran = threading.Event()
        target = State('NEW', '', '', '', 'New task', 'RUN')
        self.agent.fsm.transitions = [Transition(self.agent.fsm.current_state, target,
                                                self.agent.is_started, ran.set)]
        self.agent.impulsion_input_callback(None, 'start_procedure', None, None, self.agent.agent)
        self.assertTrue(ran.wait(2))

    def test_repeated_reset_and_stop_remain_idle_with_live_worker(self):
        self.start_worker(lambda: None)
        self.request_and_wait()
        self.request_and_wait()
        old_fsm = self.agent.fsm
        self.agent.impulsion_input_callback(None, 'stop_procedure', None, None, self.agent.agent)
        self.wait_for(lambda: self.agent.fsm is not old_fsm and not self.agent._reset_requested.is_set())
        time.sleep(0.1)
        self.assert_idle()
        self.assertTrue(self.thread.is_alive())

    def test_atc_delay_is_cancelled_before_clearance_request(self):
        self.start_worker(lambda: None)
        self.wait_for(lambda: self.agent.fsm.current_state.procedure == 'TEST')
        atc = self.agent._start_session_thread(self.agent._atc_worker, 'takeoff_clearance')
        self.wait_for(lambda: any(name == 'tts_request' and 'Montreal Tower' in value
                                 for name, value in self.writes if isinstance(value, str)))
        self.request_and_wait()
        self.assertFalse(atc.is_alive())
        self.assertNotIn(('request_takeoff_clearance', 0), self.writes)

    def test_reset_during_tts_wait(self):
        entered = threading.Event()
        def action():
            entered.set()
            return True
        self.start_worker(action)
        self.assertTrue(entered.wait(2))
        self.request_and_wait()
        self.assertTrue(self.thread.is_alive())


if __name__ == '__main__':
    unittest.main()
