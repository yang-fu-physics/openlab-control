from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from labcontrol.config import StabilityConfig  # noqa: E402
from labcontrol.events import EventManager  # noqa: E402
from labcontrol.models import Severity, StabilityState  # noqa: E402
from labcontrol.stability import StabilityEvaluator  # noqa: E402


class EventTests(unittest.TestCase):
    def test_warning_popup_is_latched_until_resolved(self) -> None:
        manager = EventManager()
        notices = []
        manager.subscribe(notices.append)
        first, first_is_new = manager.report(Severity.WARNING, "meter", "OVERLOAD", "overload")
        second, second_is_new = manager.report(Severity.WARNING, "meter", "OVERLOAD", "overload")
        self.assertTrue(first_is_new)
        self.assertFalse(second_is_new)
        self.assertEqual(second.count, 2)
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0].show_popup)
        manager.resolve("meter", "OVERLOAD")
        self.assertEqual(len(notices), 2)
        self.assertTrue(notices[1].is_resolution)
        _, third_is_new = manager.report(Severity.WARNING, "meter", "OVERLOAD", "overload")
        self.assertTrue(third_is_new)
        self.assertEqual(len(notices), 3)

    def test_info_is_not_latched(self) -> None:
        manager = EventManager()
        notices = []
        manager.subscribe(notices.append)
        manager.report(Severity.INFO, "sequence", "STEP", "one")
        manager.report(Severity.INFO, "sequence", "STEP", "two")
        self.assertEqual(len(notices), 2)
        self.assertEqual(manager.active_events(), ())

    def test_occurrence_listener_receives_latched_repeats(self) -> None:
        manager = EventManager()
        visible = []
        occurrences = []
        manager.subscribe(visible.append)
        manager.subscribe_occurrences(occurrences.append)
        manager.report(Severity.ERROR, "meter", "FAULT", "fault")
        manager.report(Severity.ERROR, "meter", "FAULT", "fault again")
        self.assertEqual(len(visible), 1)
        self.assertEqual(len(occurrences), 2)
        self.assertFalse(occurrences[-1].show_popup)
        self.assertEqual(occurrences[-1].event.count, 2)

    def test_warning_escalation_to_error_is_visible_and_latched_as_error(self) -> None:
        manager = EventManager()
        notices = []
        manager.subscribe(notices.append)
        _, warning_is_new = manager.report(
            Severity.WARNING, "meter", "LIMIT", "near limit", "channel"
        )
        escalated, error_is_new = manager.report(
            Severity.ERROR, "meter", "LIMIT", "interlock open", "channel"
        )
        self.assertTrue(warning_is_new)
        self.assertTrue(error_is_new)
        self.assertEqual(escalated.severity, Severity.ERROR)
        self.assertEqual(escalated.count, 2)
        self.assertEqual(len(notices), 2)
        self.assertTrue(notices[-1].show_popup)
        self.assertEqual(manager.active_events()[0].severity, Severity.ERROR)


class StabilityTests(unittest.TestCase):
    def test_slope_off_by_default_still_requires_uninterrupted_dwell(self):
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.5, max_slope_per_minute=0.01, dwell_seconds=1.0,
            timeout_seconds=10, window_seconds=0.2,
        ))
        for moment, value in [(0, 0.1), (0.8, 0.6), (1, -0.5), (1.5, 0.4)]:
            self.assertNotEqual(evaluator.update(value, 0, moment).state, StabilityState.STABLE)
        result = evaluator.update(0.5, 0, 2)
        self.assertEqual(result.state, StabilityState.STABLE)
        self.assertIsNone(result.slope_per_minute)

    def test_enabled_slope_blocks_in_tolerance_drift(self):
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.5, max_slope_per_minute=0.01, dwell_seconds=0,
            timeout_seconds=10, window_seconds=1, check_slope=True,
        ))
        for i in range(3):
            result = evaluator.update(i * 0.1, 0, i * 0.5)
            self.assertEqual(result.state, StabilityState.SETTLING)
        self.assertAlmostEqual(result.slope_per_minute, 12.0)

    def test_requires_tolerance_slope_and_dwell(self) -> None:
        evaluator = StabilityEvaluator(StabilityConfig(
            check_slope=True,
            tolerance=0.1,
            max_slope_per_minute=0.05,
            dwell_seconds=1.0,
            timeout_seconds=10.0,
            window_seconds=1.0,
        ))
        states = [evaluator.update(10.0, 10.0, moment).state for moment in (0.0, 0.5, 1.0, 1.5, 2.0)]
        self.assertIn(StabilityState.SETTLING, states)
        self.assertEqual(states[-1], StabilityState.STABLE)

    def test_long_device_ramp_does_not_consume_settling_timeout(self):
        evaluator = StabilityEvaluator(StabilityConfig(tolerance=0.01, max_slope_per_minute=0.01,
            dwell_seconds=1.0, timeout_seconds=1800.0, window_seconds=1.0))
        for moment in (0.0, 1800.0, 3600.0):
            result = evaluator.update(100.0, 3.0, moment, ready=False, moving=True)
            self.assertNotEqual(result.state, StabilityState.TIMED_OUT)
            self.assertEqual(result.elapsed_seconds, 0.0)
        result = evaluator.update(4.0, 3.0, 3601.0, ready=True)
        self.assertEqual(result.elapsed_seconds, 0.0)
        result = evaluator.update(4.0, 3.0, 5402.0, ready=True)
        self.assertEqual(result.state, StabilityState.TIMED_OUT)

    def test_not_ready_without_moving_still_consumes_timeout(self):
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.01, max_slope_per_minute=0.01,
            dwell_seconds=1.0, timeout_seconds=2.0, window_seconds=1.0))
        evaluator.update(3.0, 3.0, 0.0, ready=False)
        result = evaluator.update(3.0, 3.0, 2.1, ready=False)
        self.assertEqual(result.state, StabilityState.TIMED_OUT)
        self.assertEqual(result.elapsed_seconds, 2.1)

    def test_moving_without_ready_flag_blocks_stability_and_timeout(self):
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.01, max_slope_per_minute=0.01,
            dwell_seconds=1.0, timeout_seconds=2.0, window_seconds=1.0))
        for moment in (0.0, 0.5, 1.0, 1.5, 3.0):
            result = evaluator.update(3.0, 3.0, moment, moving=True)
            self.assertNotIn(result.state, (StabilityState.STABLE, StabilityState.TIMED_OUT))
        self.assertEqual(result.elapsed_seconds, 0.0)

    def test_timeout(self) -> None:
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.01,
            max_slope_per_minute=0.01,
            dwell_seconds=1.0,
            timeout_seconds=2.0,
            window_seconds=1.0,
        ))
        evaluator.update(0.0, 10.0, 0.0)
        result = evaluator.update(0.1, 10.0, 2.1)
        self.assertEqual(result.state, StabilityState.TIMED_OUT)

    def test_instrument_flag_is_an_extra_gate_not_a_stability_shortcut(self) -> None:
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.1,
            max_slope_per_minute=0.05,
            dwell_seconds=0.5,
            timeout_seconds=10.0,
            window_seconds=1.0,
        ))
        for moment in (0.0, 0.5, 1.0, 1.5):
            blocked = evaluator.update(
                10.0,
                10.0,
                moment,
                ready=False,
            )
        self.assertEqual(blocked.state, StabilityState.SETTLING)
        first_allowed = evaluator.update(
            10.0,
            10.0,
            2.0,
            ready=True,
        )
        stable = evaluator.update(
            10.0,
            10.0,
            2.5,
            ready=True,
        )
        self.assertEqual(first_allowed.state, StabilityState.SETTLING)
        self.assertEqual(stable.state, StabilityState.STABLE)

    def test_disturbance_after_stabilizing_does_not_immediately_time_out(self) -> None:
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.01,
            max_slope_per_minute=0.05,
            dwell_seconds=1.0,
            timeout_seconds=5.0,
            window_seconds=1.0,
        ))
        for moment in (0.0, 0.5, 1.0, 1.5, 2.0):
            last = evaluator.update(2.0, 2.0, moment)
        self.assertEqual(last.state, StabilityState.STABLE)

        disturbed = evaluator.update(2.02, 2.0, 10.0)
        self.assertEqual(disturbed.state, StabilityState.MOVING)

    def test_pause_freezes_stability_timeout_clock(self) -> None:
        evaluator = StabilityEvaluator(StabilityConfig(
            tolerance=0.01,
            max_slope_per_minute=0.01,
            dwell_seconds=1.0,
            timeout_seconds=2.0,
            window_seconds=1.0,
        ))
        evaluator.update(0.0, 10.0, 0.0)
        evaluator.set_paused(True, 1.0)
        paused_result = evaluator.update(0.1, 10.0, 10.0)
        self.assertEqual(paused_result.state, StabilityState.MOVING)
        evaluator.set_paused(False, 10.0)
        resumed = evaluator.update(0.1, 10.0, 10.5)
        self.assertEqual(resumed.state, StabilityState.MOVING)
        timed_out = evaluator.update(0.1, 10.0, 11.2)
        self.assertEqual(timed_out.state, StabilityState.TIMED_OUT)


if __name__ == "__main__":
    unittest.main()
