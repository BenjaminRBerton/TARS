"""PANPAN custom-allocation regressions without native bus or audio."""
import contextlib
import io
import itertools
import sys
import unittest
from unittest.mock import Mock, patch

for name in ('ingescape', 'sounddevice', 'soundfile'):
    sys.modules.setdefault(name, Mock())

from Core.agent import TarsAgent, ApprovalStatus as Status


class PanpanTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.agent = TarsAgent()
        self.agent.string_input_callback(None, 'load_csv', None,
                                        'P04_20260414_151455_briefing_export.csv', self.agent.agent)
        self.announce = self.agent.states[('DECLARE PANPAN', 'ATC', 'ANNOUNCE PANPAN AND REQUEST VECTOR')]
        self.readback = self.agent.states[('DECLARE PANPAN', 'ATC', 'READBACK')]
        self.heading = self.agent.states[('DECLARE PANPAN', 'Heading', 'SET ACCORDINGLY')]
        self.altitude = self.agent.states[('DECLARE PANPAN', 'Altitude', 'SET ACCORDINGLY')]
        self.after = self.agent.states[('AFTER TAKEOFF', 'Checklist', 'ORDER START')]
        self.enterContext(patch.object(self.agent, 'on_speak_action'))

    def eligible(self, state):
        return [t for t in self.agent.fsm.transitions if t.from_state == state and t.condition()]

    def advance(self, state):
        transitions = self.eligible(state)
        self.assertEqual(len(transitions), 1)
        transition = transitions[0]
        if transition.transition_action:
            transition.transition_action()
        # Match FSMWorker's consumption of input before executing the next action.
        self.agent.task_acked[0] = False
        self.agent.task_approval_status[0] = Status.NOT_ANSWERED
        self.agent.fsm.current_state = transition.to_state
        if transition.action:
            transition.action()
        return transition.to_state

    def test_p04_announcement_acknowledgment_skips_to_after_takeoff(self):
        self.assertEqual(self.eligible(self.announce), [])
        self.agent.task_acked[0] = True
        with patch.object(self.agent, 'contact_atc_action') as contact_atc:
            self.assertEqual(self.advance(self.announce), self.after)
            contact_atc.assert_not_called()
        self.assertFalse(self.agent.task_acked[0])
        self.agent.on_speak_action.assert_not_called()

    def test_manual_readback_and_vector_sensor_checks(self):
        self.agent.task_acked[0] = True
        self.assertEqual(self.advance(self.readback), self.heading)
        self.agent.agent.heading_sel_i = self.agent.VECTOR_HEADING + 10
        self.agent.task_acked[0] = True
        self.assertEqual(self.eligible(self.heading), [])
        self.agent.agent.heading_sel_i = self.agent.VECTOR_HEADING
        self.assertEqual(self.advance(self.heading), self.altitude)
        self.agent.agent.alt_sel_i = self.agent.VECTOR_ALTITUDE + 500
        self.agent.task_acked[0] = True
        self.assertEqual(self.eligible(self.altitude), [])
        self.agent.agent.alt_sel_i = self.agent.VECTOR_ALTITUDE
        self.assertEqual(self.advance(self.altitude), self.after)

    def test_announcement_independent_of_next_checklist_role(self):
        for role, next_role, approval, ack in itertools.product(
                ('performer', 'supporter', None, ''), ('performer', 'supporter', None, ''),
                (Status.NOT_ANSWERED, Status.APPROVED, Status.DENIED), (False, True)):
            with self.subTest(role=role, next_role=next_role, approval=approval, ack=ack):
                self.announce.autonomy_role = role
                self.after.autonomy_role = next_role
                self.agent.task_approval_status[0] = approval
                self.agent.task_acked[0] = ack
                expected = []
                if role == 'performer':
                    if approval == Status.APPROVED:
                        expected = [self.readback]
                    elif approval == Status.DENIED:
                        expected = [self.after]
                elif ack:
                    expected = [self.after if role == 'supporter' else self.readback]
                self.assertEqual([t.to_state for t in self.eligible(self.announce)], expected)

    def test_vector_permissions_follow_navigation_roles(self):
        for heading_role, altitude_role in itertools.product(('performer', 'supporter', None, ''), repeat=2):
            self.heading.autonomy_role = heading_role
            self.altitude.autonomy_role = altitude_role
            automatic = 'performer' in (heading_role, altitude_role)
            for approval in (Status.NOT_ANSWERED, Status.APPROVED, Status.DENIED):
                for ack in (False, True):
                    with self.subTest(heading=heading_role, altitude=altitude_role, approval=approval, ack=ack):
                        self.agent.task_approval_status[0] = approval
                        self.agent.task_acked[0] = ack
                        expected = approval != Status.NOT_ANSWERED if automatic else ack
                        self.assertEqual(len(self.eligible(self.readback)), int(expected))

    def test_altitude_permission_survives_consumed_approval(self):
        self.heading.autonomy_role = 'supporter'
        self.altitude.autonomy_role = 'performer'
        for approval in (Status.APPROVED, Status.DENIED):
            self.agent.send_vector_signals()
            self.agent.task_approval_status[0] = approval
            self.assertEqual(self.advance(self.readback), self.heading)
            self.agent.agent.heading_sel_i = self.agent.VECTOR_HEADING
            with patch.object(self.agent, 'set_altitude_action_vectors') as set_altitude:
                self.assertEqual(self.advance(self.heading), self.altitude)
                self.assertEqual(set_altitude.call_count, int(approval == Status.APPROVED))

    def test_atc_completion_does_not_erase_new_approval(self):
        self.agent.task_approval_status[0] = Status.APPROVED
        with patch.object(self.agent, '_ensure_freq'), patch.object(self.agent.atc_stop_event, 'wait', return_value=True):
            self.agent._atc_worker('panpan')
        self.assertEqual(self.agent.task_approval_status[0], Status.APPROVED)


if __name__ == '__main__':
    unittest.main()
