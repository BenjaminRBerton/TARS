"""Procedure boundaries use the whole allocation, including live role changes."""
import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

for name in ('ingescape', 'sounddevice', 'soundfile'):
    sys.modules.setdefault(name, Mock())

from Core.agent import TarsAgent
from Core.fsm import Transition
from Core.fsm_worker import FSMWorker


class ProcedureBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.agent = TarsAgent()
        self.load('P07_20260418_153028_briefing_export.csv')

    def load(self, filename):
        self.agent.string_input_callback(None, 'load_csv', None, filename, self.agent.agent)

    def step(self, transition, ack=True, override=False):
        agent = self.agent
        agent.fsm.current_state = transition.from_state
        agent.fsm.transitions = [transition]
        agent.task_acked[0] = False
        if ack:
            agent.impulsion_input_callback(None, 'task_acknowledged', None, None, agent.agent)
        worker = FSMWorker(agent)
        worker.force_override = override
        # Run a real worker iteration, isolating publication and simulator actions.
        with patch.object(agent, '_sleep', side_effect=lambda _: setattr(worker, 'should_stop', True)), \
                patch.object(worker, '_notify_state'), patch.object(worker, '_execute_action'), \
                patch.object(worker, '_handle_failed_acknowledgment'):
            worker._run_session()
        return agent.fsm.current_state

    def test_p07_altitude_acknowledgment_advances_to_takeoff(self):
        source = self.agent.states[('LINE-UP AND HOLD', 'Select Altitude', 'PRESET AS CLEARED')]
        target = self.agent.states[('TAKEOFF', 'CAS', 'CHECK CLEAR')]
        self.assertFalse(source.autonomy_role)
        self.assertFalse(target.autonomy_role)
        transition = next(t for t in self.agent.fsm.transitions if t.from_state == source and t.to_state == target)
        self.assertEqual(self.step(transition, ack=False), source)
        self.assertEqual(self.step(transition), target)
        self.assertFalse(self.agent.task_acked[0])

    def test_all_participant_human_only_boundaries_allow_acknowledgment(self):
        files = sorted((Path(__file__).resolve().parents[1] / 'Core').glob('P[0-9][0-9]_*.csv'))
        checked = 0
        for csv_file in files:
            self.load(csv_file.name)
            self.assertFalse(self.agent.is_baseline_allocation())
            # Rebuild edges because step isolates a single transition.
            with contextlib.redirect_stdout(io.StringIO()):
                template = TarsAgent()
            for edge in template.fsm.transitions:
                source = self.agent.states[(edge.from_state.procedure, edge.from_state.task_object, edge.from_state.value)]
                target = self.agent.states[(edge.to_state.procedure, edge.to_state.task_object, edge.to_state.value)]
                if source.procedure == target.procedure or source.autonomy_role or target.autonomy_role:
                    continue
                with self.subTest(csv=csv_file.name, source=source, target=target):
                    transition = Transition(source, target, self.agent.is_acked)
                    self.assertEqual(self.step(transition), target)
                    checked += 1
        self.assertGreater(checked, 0)

    def test_baseline_boundary_restriction_tracks_live_roles(self):
        source = self.agent.states[('LINE-UP AND HOLD', 'Select Altitude', 'PRESET AS CLEARED')]
        target = self.agent.states[('TAKEOFF', 'CAS', 'CHECK CLEAR')]
        for state in self.agent.states.values():
            state.autonomy_role = None
        transition = Transition(source, target, self.agent.is_acked)
        self.assertEqual(self.step(transition), source)
        unrelated = self.agent.states[('DECLARE PANPAN', 'ATC', 'READBACK')]
        unrelated.autonomy_role = 'supporter'
        self.assertEqual(self.step(transition), target)
        unrelated.autonomy_role = ''
        self.assertEqual(self.step(transition), source)
        self.assertEqual(self.step(transition, ack=False, override=True), target)

    def test_baseline_shortcuts_do_not_activate_for_custom_allocations(self):
        keys = [
            (('ENG FAILURE DURING TAKEOFF', 'Check', 'SAFE ALTITUDE REACHED'),
             ('ENG FAILURE DURING TAKEOFF', 'Altitude', 'CHECK 1500ft AGL')),
            (('ENGINE FIRE', 'Illuminated ENGINE FIRE Switch', 'LIFT COVER AND PUSH'),
             ('ENGINE FIRE', 'Checklist', 'ORDER START')),
            (('ENG FAILURE DURING TAKEOFF', 'ATC', 'CONTACT'),
             ('ENG FAILURE DURING TAKEOFF', 'ATC', 'READBACK')),
        ]
        for source_key, target_key in keys:
            source, target = self.agent.states[source_key], self.agent.states[target_key]
            transition = next(t for t in self.agent.fsm.transitions if t.from_state == source and t.to_state == target)
            source.autonomy_role = None
            self.agent.task_acked[0] = True
            self.assertFalse(transition.condition())
        for state in self.agent.states.values():
            state.autonomy_role = None
        self.assertTrue(self.agent.is_baseline_allocation())
        for source_key, target_key in keys:
            transition = next(t for t in self.agent.fsm.transitions
                              if t.from_state == self.agent.states[source_key] and t.to_state == self.agent.states[target_key])
            self.assertTrue(transition.condition())


if __name__ == '__main__':
    unittest.main()
