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
        worker = getattr(self.agent, 'fsm_worker', None)
        if worker is not None:
            worker.stop()
            if worker._thread is not None:
                worker._thread.join(2)
                self.assertFalse(worker._thread.is_alive())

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
        self.wait_for(lambda: not agent._reset_requested.is_set())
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

    def jump(self, state):
        self.agent.string_input_callback(None, 'force_state_jump', None, json.dumps({
            'procedure': state.procedure, 'task_object': state.task_object, 'value': state.value
        }), self.agent.agent)

    def jump_target(self, action=None):
        target = State('JUMP', '', '', '', 'Jump target', 'WAIT', autonomy_role='supporter')
        self.agent.states[('JUMP', 'Jump target', 'WAIT')] = target
        self.agent.fsm.transitions.append(Transition(self.agent.fsm.current_state, target,
                                                    lambda: False, action=action))
        return target

    def test_jump_publishes_before_waiting_and_accepts_acknowledgment(self):
        entered, completed = threading.Event(), threading.Event()
        def action():
            entered.set()
            while not self.agent.is_acked():
                self.agent._sleep(0.01)
            completed.set()
        self.agent.fsm.transitions = []
        target = self.jump_target(action)
        self.jump(target)
        self.assertTrue(entered.wait(2))
        self.assertEqual(self.agent.fsm.current_state, target)
        self.assertEqual(self.outputs['current_task_object'], 'Jump target')
        self.assertEqual(self.outputs['current_task_value'], 'WAIT')
        self.assertEqual(self.outputs['current_procedure'], 'JUMP')
        self.assertEqual(self.outputs['current_task_autonomy_role'], 'supporter')
        self.assertEqual(json.loads(self.outputs['current_state'])['task_object'], 'Jump target')
        self.assertEqual(self.outputs['next_state'], '{}')
        self.assertEqual(self.outputs['countdown_current'], 0)
        self.agent.impulsion_input_callback(None, 'task_acknowledged', None, None, self.agent.agent)
        self.assertTrue(completed.wait(2))

    def test_jump_cancels_old_transition_after_its_condition_returns(self):
        entered, release = threading.Event(), threading.Event()
        old_action = Mock()
        def condition():
            entered.set()
            release.wait(2)
            return True
        initial = self.agent.fsm.current_state
        old_target = State('OLD', '', '', '', 'Old target', 'RUN')
        self.agent.fsm.transitions = [Transition(initial, old_target, condition, old_action)]
        target = self.jump_target()
        self.agent.fsm_worker = FSMWorker(self.agent)
        self.thread = self.agent.fsm_worker.start()
        self.assertTrue(entered.wait(2))
        self.jump(target)
        release.set()
        self.wait_for(lambda: self.agent.fsm.current_state == target)
        time.sleep(0.1)
        self.assertEqual(self.agent.fsm.current_state, target)
        old_action.assert_not_called()
        self.assertNotIn(('current_task_object', 'Old target'), self.writes)

    def test_reset_cancels_waiting_jump_action(self):
        entered = threading.Event()
        stale_output = Mock()
        def action():
            entered.set()
            self.agent._sleep(30)
            stale_output()
        self.agent.fsm.transitions = []
        target = self.jump_target(action)
        self.jump(target)
        self.assertTrue(entered.wait(2))
        self.request_and_wait()
        time.sleep(0.1)
        stale_output.assert_not_called()
        self.assert_idle()

    def test_reset_recovers_stopped_worker(self):
        self.start_worker(lambda: None)
        self.wait_for(lambda: self.agent.fsm.current_state.procedure == 'TEST')
        self.agent.fsm_worker.stop()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())
        self.request_and_wait()
        self.assertTrue(self.agent.fsm_worker._thread.is_alive())

    def test_audio_cleanup_failure_does_not_block_reset_publication(self):
        with patch('Core.agent.sd.stop', side_effect=RuntimeError('Audio unavailable')):
            self.request_and_wait()
        self.assert_idle()
        self.assertFalse(self.agent._reset_requested.is_set())

    def test_commands_during_reset_are_not_dropped(self):
        target = self.agent.states[('FINISHED', 'Finished', 'COMPLETED')]
        with self.agent._input_lock:
            self.agent.reset_agent()
            self.jump(target)
        self.wait_for(lambda: not self.agent._reset_requested.is_set())
        self.assertEqual(self.agent.fsm.current_state.procedure, 'FINISHED')
        self.assertEqual(self.outputs['current_task_object'], 'Finished')

    def test_reset_supersedes_queued_jump(self):
        with self.agent._input_lock:
            target = self.jump_target()
            self.jump(target)
            self.agent.reset_agent()
        self.wait_for(lambda: not self.agent._reset_requested.is_set())
        self.assert_idle()
        self.assertNotIn(('current_task_object', 'Jump target'), self.writes)

    def test_condition_exception_does_not_kill_worker_or_disable_reset(self):
        attempted = threading.Event()
        def bad_condition():
            attempted.set()
            raise TypeError('Unavailable sensor')
        self.agent.fsm.transitions = [Transition(self.agent.fsm.current_state,
                                               State('TEST', '', '', '', 'Task', 'RUN'), bad_condition)]
        self.agent.fsm_worker = FSMWorker(self.agent)
        with contextlib.redirect_stderr(io.StringIO()):
            self.thread = self.agent.fsm_worker.start()
            self.assertTrue(attempted.wait(2))
            self.request_and_wait()
        self.assertTrue(self.thread.is_alive())

    def test_immediate_gui_response_to_jump_publication_is_accepted(self):
        original_write = self.bus.output_set_string.side_effect
        def write(name, value):
            original_write(name, value)
            if name == 'current_state' and json.loads(value)['procedure'] == 'JUMP':
                self.agent.impulsion_input_callback(None, 'task_acknowledged', None, None, self.agent.agent)
        self.bus.output_set_string.side_effect = write
        self.agent.popup_active = True  # Previous task's modal is being closed.
        self.agent.fsm.transitions = []
        target = self.jump_target()
        self.jump(target)
        self.wait_for(lambda: self.outputs.get('current_procedure') == 'JUMP')
        self.wait_for(lambda: self.agent.task_acked[0])

    def test_jump_to_idle_clears_start_latch(self):
        self.agent.is_on_off[0] = True
        idle = self.agent.states[('IDLE', 'Idle', 'WAITING')]
        self.jump(idle)
        self.wait_for(lambda: not self.agent._reset_requested.is_set())
        time.sleep(0.1)
        self.assert_idle()

    def test_invalid_jump_does_not_interrupt_current_execution(self):
        for payload in ('not json', '[]', '{}', json.dumps({
                'procedure': 'MISSING', 'task_object': 'Unknown', 'value': 'WAIT'})):
            self.agent.request_state_jump(payload)
        self.assertFalse(self.agent._reset_requested.is_set())
        self.assertFalse(self.agent._control_queue)
        self.assertIsNone(getattr(self.agent, 'fsm_worker', None))


if __name__ == '__main__':
    unittest.main()
