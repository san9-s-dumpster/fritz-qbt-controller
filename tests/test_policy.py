import unittest

from fritz_qbt.policy import Policy


class PolicyTests(unittest.TestCase):
    def test_high_boundary_enables_immediately(self):
        self.assertTrue(Policy().decide(60, False, 0).alternative)

    def test_low_boundary_restores_with_hold_disabled(self):
        self.assertFalse(Policy(min_hold_seconds=0).decide(45, True, 0).alternative)

    def test_band_preserves_both_modes(self):
        for current in (False, True):
            for value in (45.01, 50, 59.99):
                with self.subTest(current=current, value=value):
                    self.assertEqual(Policy().decide(value, current, 0).alternative, current)

    def test_hold_boundary_and_no_extension_from_high_sample(self):
        policy = Policy()
        policy.observe(True, 100)
        self.assertTrue(policy.decide(45, True, 279.99).alternative)
        self.assertTrue(policy.decide(80, True, 280).alternative)
        self.assertFalse(policy.decide(45, True, 281).alternative)

    def test_restart_with_alternative_mode_starts_full_hold(self):
        policy = Policy()
        self.assertTrue(policy.decide(0, True, 10000).alternative)
        self.assertFalse(policy.decide(0, True, 10180).alternative)

    def test_external_mode_change_resets_hold(self):
        policy = Policy()
        policy.observe(True, 0)
        policy.observe(False, 10)
        policy.observe(True, 20)
        self.assertTrue(policy.decide(40, True, 199).alternative)
        self.assertFalse(policy.decide(40, True, 200).alternative)

    def test_custom_thresholds(self):
        policy = Policy(80, 30, 0)
        self.assertFalse(policy.decide(60, False, 0).alternative)
        self.assertTrue(policy.decide(80, False, 0).alternative)
        self.assertTrue(policy.decide(31, True, 0).alternative)
        self.assertFalse(policy.decide(30, True, 0).alternative)
