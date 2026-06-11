"""Tests for lib/alert_lifecycle.py — system_state computation + transition routing."""
import unittest
import time

from lib.alert_lifecycle import (
    compute_system_state, is_notifiable_transition,
    LOOKING_TO_ENTER, ACTIVE, APPROACHING_TARGET, HIT_TARGET,
    INVALIDATED, STOPPED_OUT, EXPIRED,
    USER_STATES, SYSTEM_STATES, TERMINAL_SYSTEM_STATES,
)


def alert(**over):
    """Build an alert dict with defaults; override fields as needed."""
    a = {
        "id": 1, "ticker": "NVDA", "setup_type": "pin_magnet",
        "direction": "bullish", "entry_spot": 100.0,
        "target_strike": 102.0,
        "fired_at": time.time(),
        "max_favorable_spot": 100.0, "max_adverse_spot": 100.0,
        "system_state": None, "user_state": None,
    }
    a.update(over)
    return a


class TestSystemStateComputation(unittest.TestCase):
    def test_fresh_alert_at_entry_is_looking_to_enter(self):
        a = alert(fired_at=time.time() - 60)   # 1 min old
        state, _ = compute_system_state(a, spot=100.05)   # within 0.3% of entry
        self.assertEqual(state, LOOKING_TO_ENTER)

    def test_default_state_is_active(self):
        a = alert(fired_at=time.time() - 1800)   # 30 min old, past the looking window
        state, _ = compute_system_state(a, spot=100.5)   # halfway between entry and target
        self.assertEqual(state, ACTIVE)

    def test_approaching_target_when_75pct_covered(self):
        # entry 100, target 102 → 75% covered means spot >= 101.5
        a = alert(fired_at=time.time() - 3600)
        state, _ = compute_system_state(a, spot=101.6)
        self.assertEqual(state, APPROACHING_TARGET)

    def test_hit_target_when_favorable_peak_reaches_target(self):
        a = alert(max_favorable_spot=102.05)   # peak passed target
        state, _ = compute_system_state(a, spot=101.5)   # spot pulled back, doesn't matter
        self.assertEqual(state, HIT_TARGET)

    def test_stopped_out_when_adverse_exceeds_threshold(self):
        # entry 100, bullish, peak adverse 99.4 = -0.6% past the 0.5% stop
        a = alert(max_adverse_spot=99.4)
        state, reason = compute_system_state(a, spot=99.6)
        self.assertEqual(state, STOPPED_OUT)
        self.assertIn("0.5%", reason)

    def test_pin_magnet_invalidates_at_0_6_pct_adverse(self):
        # entry 100, bullish, spot dropped to 99.35 (adverse 0.65%) but peak adverse not yet at -0.5%
        a = alert(max_adverse_spot=99.4)   # this triggers stopped_out actually
        # Use one where max_adverse is shallower
        a = alert(max_adverse_spot=99.6)   # only 0.4% adverse → no stopped_out
        state, reason = compute_system_state(a, spot=99.35)   # current adverse 0.65%
        self.assertEqual(state, INVALIDATED)
        self.assertIn("pin thesis", reason)

    def test_terminal_state_sticks(self):
        a = alert(system_state=HIT_TARGET)
        state, _ = compute_system_state(a, spot=98.0)   # major adverse move
        self.assertEqual(state, HIT_TARGET)

    def test_expired_after_horizon(self):
        a = alert(fired_at=time.time() - 9 * 3600)   # 9h old, past 6h expiry
        state, _ = compute_system_state(a, spot=100.5)
        self.assertEqual(state, EXPIRED)

    def test_bearish_setup_invalidates_when_spot_rallies(self):
        a = alert(direction="bearish", entry_spot=100.0, target_strike=98.0,
                   max_adverse_spot=100.0, max_favorable_spot=100.0)
        state, _ = compute_system_state(a, spot=100.7)   # 0.7% above entry → invalidated
        self.assertEqual(state, INVALIDATED)

    def test_wall_rejection_invalidates_when_spot_closes_through(self):
        a = alert(setup_type="wall_rejection", entry_spot=100.0, target_strike=101.0,
                   max_adverse_spot=100.0, max_favorable_spot=100.0)
        # spot rallied past wall by > 0.3%  → no rejection
        state, reason = compute_system_state(a, spot=101.4)
        self.assertEqual(state, INVALIDATED)
        self.assertIn("closed through", reason)


class TestTransitionRouting(unittest.TestCase):
    def test_active_to_invalidated_is_notifiable(self):
        self.assertEqual(is_notifiable_transition(ACTIVE, INVALIDATED), "invalidated")

    def test_active_to_hit_target_is_notifiable(self):
        self.assertEqual(is_notifiable_transition(ACTIVE, HIT_TARGET), "hit_target")

    def test_active_to_approaching_target_is_notifiable(self):
        self.assertEqual(is_notifiable_transition(ACTIVE, APPROACHING_TARGET), "approaching_target")

    def test_terminal_to_terminal_is_not_renotified(self):
        # If somehow we transition from one terminal to another, no notification
        self.assertIsNone(is_notifiable_transition(HIT_TARGET, INVALIDATED))

    def test_looking_to_active_is_silent(self):
        # Just a state shift, no actionable signal
        self.assertIsNone(is_notifiable_transition(LOOKING_TO_ENTER, ACTIVE))

    def test_none_to_invalidated_is_notifiable(self):
        # First-ever computation that lands on a terminal state
        self.assertEqual(is_notifiable_transition(None, INVALIDATED), "invalidated")


class TestEnumSanity(unittest.TestCase):
    def test_terminal_states_subset_of_system_states(self):
        for s in TERMINAL_SYSTEM_STATES:
            self.assertIn(s, SYSTEM_STATES)

    def test_no_overlap_user_system(self):
        # Sanity: state vocabularies don't accidentally collide
        self.assertEqual(set(USER_STATES) & set(SYSTEM_STATES), set())


if __name__ == "__main__":
    unittest.main()
