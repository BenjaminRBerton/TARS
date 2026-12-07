"""Speed-driven takeoff progression without bus or audio dependencies."""
import contextlib
import io
import sys
import unittest
from unittest.mock import Mock, patch

for name in ('ingescape', 'sounddevice', 'soundfile'):
    sys.modules.setdefault(name, Mock())

from Core.agent import TarsAgent, AIRSPEED_ALIVE_THRESHOLD


class AirspeedAliveTests(unittest.TestCase):
    def test_speed_controls_progression_for_every_allocation(self):
        with contextlib.redirect_stdout(io.StringIO()):
            agent = TarsAgent()
        alive = agent.states[('TAKEOFF', '"Airspeed\'s alive"', 'ANNOUNCE')]
        seventy = agent.states[('TAKEOFF', '"70 kts"', 'ANNOUNCE')]
        transition = next(t for t in agent.fsm.transitions
                          if t.from_state == alive and t.to_state == seventy)
        for role in (None, '', 'supporter', 'performer'):
            alive.autonomy_role = role
            for acknowledged in (False, True):
                agent.task_acked = [acknowledged]
                for speed, expected in ((None, False), (0, False),
                                        (AIRSPEED_ALIVE_THRESHOLD, False),
                                        (AIRSPEED_ALIVE_THRESHOLD + 1, True), (70, True)):
                    with self.subTest(role=role, acknowledged=acknowledged, speed=speed):
                        agent.agent.airspeed_i = speed
                        self.assertEqual(transition.condition(), expected)
            with patch.object(agent, 'on_speak_action') as speak:
                transition.transition_action()
                if role == 'performer':
                    speak.assert_called_once_with(alive.callout)
                else:
                    speak.assert_not_called()


if __name__ == '__main__':
    unittest.main()
