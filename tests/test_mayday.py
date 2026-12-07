"""Mayday approval regression tests without bus or audio dependencies."""
import contextlib
import io
import sys
import unittest
from unittest.mock import Mock, patch

for name in ('ingescape', 'sounddevice', 'soundfile'):
    sys.modules.setdefault(name, Mock())

from Core.agent import TarsAgent, ApprovalStatus


class MaydayApprovalTests(unittest.TestCase):
    def test_approval_uses_mayday_allocation_not_next_checklist(self):
        with contextlib.redirect_stdout(io.StringIO()):
            agent = TarsAgent()
        contact = agent.states[('ENG FAILURE DURING TAKEOFF', 'ATC', 'CONTACT')]
        checklist = agent.states[('ENGINE FIRE', 'Checklist', 'ORDER START')]
        transition = next(t for t in agent.fsm.transitions
                          if t.from_state == contact and t.to_state == checklist)
        agent.fsm.current_state = contact
        for next_role in ('performer', 'supporter', None):
            checklist.autonomy_role = next_role
            for contact_role in ('performer', 'supporter', None):
                contact.autonomy_role = contact_role
                for approval in (ApprovalStatus.NOT_ANSWERED, ApprovalStatus.APPROVED, ApprovalStatus.DENIED):
                    for acknowledged in (False, True):
                        with self.subTest(next_role=next_role, contact_role=contact_role,
                                          approval=approval, acknowledged=acknowledged):
                            agent.task_approval_status = [approval]
                            agent.task_acked = [acknowledged]
                            expected = (approval == ApprovalStatus.APPROVED
                                        if contact_role == 'performer' else acknowledged)
                            self.assertEqual(transition.condition(), expected)
            contact.autonomy_role = 'performer'
            agent.task_approval_status = [ApprovalStatus.APPROVED]
            agent.task_acked = [False]
            with patch.object(agent, 'contact_atc_action') as contact_atc:
                self.assertTrue(transition.condition())
                transition.transition_action()
                contact_atc.assert_called_once_with('mayday')
                self.assertEqual(agent.task_approval_status, [ApprovalStatus.NOT_ANSWERED])


if __name__ == '__main__':
    unittest.main()
