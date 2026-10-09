import unittest

from fritz_qbt.docsis import ModulationDecision, ModulationRecovery


DEGRADED = ModulationDecision(False, "8-QAM")
EMERGENCY = ModulationDecision(True, "4-QAM")


class ModulationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.recovery = ModulationRecovery()

    def test_initial_healthy_state_needs_no_hold(self):
        self.recovery.observe(None, 0)
        self.assertFalse(self.recovery.degraded)

    def test_persistent_8qam_never_restarts_or_clears_cautious_profile(self):
        self.assertTrue(self.recovery.observe(DEGRADED, 0))
        for now in range(60, 601, 60):
            self.assertFalse(self.recovery.observe(DEGRADED, now))
            self.assertTrue(self.recovery.degraded)
            self.assertIsNone(self.recovery.healthy_remaining(now))

    def test_three_minutes_of_healthy_observations_restore_normal_profile(self):
        self.recovery.observe(DEGRADED, 0)
        for now in (60, 120, 180):
            self.recovery.observe(None, now)
            self.assertTrue(self.recovery.degraded)
            self.assertEqual(self.recovery.healthy_remaining(now), 240 - now)
        self.recovery.observe(None, 240)
        self.assertFalse(self.recovery.degraded)

    def test_regression_and_errors_restart_healthy_hold(self):
        for regression in (DEGRADED, EMERGENCY, "query failure"):
            self.recovery = ModulationRecovery()
            self.recovery.observe(DEGRADED, 0)
            self.recovery.observe(None, 60)
            self.recovery.observe(None, 120)
            if regression == "query failure":
                self.recovery.reset_health()
            else:
                self.recovery.observe(regression, 180)
            self.recovery.observe(None, 240)
            self.assertEqual(self.recovery.healthy_remaining(240), 180)
            self.assertTrue(self.recovery.degraded)

    def test_gaps_and_clock_regressions_cannot_establish_continuous_health(self):
        self.recovery.observe(DEGRADED, 0)
        self.recovery.observe(None, 60)
        self.recovery.observe(None, 180)
        self.assertEqual(self.recovery.healthy_remaining(180), 180)
        self.recovery.observe(None, 179)
        self.assertEqual(self.recovery.healthy_remaining(179), 180)

    def test_zero_hold_can_restore_on_first_healthy_observation(self):
        recovery = ModulationRecovery(healthy_hold_seconds=0)
        recovery.observe(EMERGENCY, 0)
        recovery.observe(None, 60)
        self.assertFalse(recovery.degraded)
