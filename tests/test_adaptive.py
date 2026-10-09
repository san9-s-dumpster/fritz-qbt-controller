from dataclasses import replace
import unittest

from fritz_qbt.adaptive import AdaptivePolicy, AdaptiveSettings, AdaptiveProfile
from fritz_qbt.fritzbox import Sample
from fritz_qbt.telemetry import UploadWindow
from fritz_qbt.tiers import TierSettings, cap_bytes


class AdaptivePolicyTests(unittest.TestCase):
    def setUp(self):
        self.settings = AdaptiveSettings(shadow_enabled=True)
        self.policy = AdaptivePolicy(self.settings, TierSettings())

    def decide(self, total=40, own=20, average=2_000_000, current=None, now=0):
        window = None if average is None else UploadWindow(average, 60, 60)
        current = cap_bytes(2500) if current is None else current
        return self.policy.decide(Sample(1000 + now, total, own), current, window, now)

    def test_generous_credit_is_bounded_by_both_own_and_actual_upload(self):
        decision = self.decide(total=70)
        self.assertEqual(decision.credited_percent, 20)
        self.assertEqual(decision.background_percent, 50)
        self.assertLessEqual(decision.budget_bytes, 2_500_000)
        self.policy.reset()
        decision = self.decide(total=70, own=2)
        self.assertEqual(decision.credited_percent, 2)
        self.assertLessEqual(decision.upload_bytes, 700_000)
        self.policy.reset()
        decision = self.decide(average=500_000)
        self.assertEqual(decision.credited_percent, 5)

    def test_idle_upload_gets_no_credit_for_own_or_for_an_unused_cap(self):
        decision = self.decide(average=0)
        self.assertEqual(decision.credited_percent, 0)
        self.assertEqual(decision.background_percent, 40)
        for now in (60, 120, 180, 240):
            decision = self.decide(average=0, now=now)
        self.assertEqual(decision.upload_bytes, cap_bytes(2500))
        self.assertIn("not substantially used", decision.reason)

    def test_recovery_wait_then_bounded_increases_without_rewaiting(self):
        for now in (0, 60, 120):
            decision = self.decide(now=now)
            self.assertEqual(decision.upload_bytes, cap_bytes(2500))
            self.assertIn("waiting", decision.reason)
        first = self.decide(now=180)
        self.assertGreater(first.upload_bytes, cap_bytes(2500))
        self.assertLessEqual(first.upload_bytes - cap_bytes(2500), 500_000)
        second = self.decide(own=30, average=3_000_000, current=first.upload_bytes, now=240)
        self.assertGreater(second.upload_bytes, first.upload_bytes)
        self.assertEqual(second.reason, "bounded ramp")

    def test_fractional_poll_jitter_within_one_second_completes_recovery(self):
        self.decide(now=0)
        self.decide(now=60)
        self.decide(now=120)
        waiting = self.decide(now=178.99)
        self.assertEqual(waiting.upload_bytes, cap_bytes(2500))
        self.assertIn("2s remaining", waiting.reason)
        ready = self.decide(now=179.991)
        self.assertGreater(ready.upload_bytes, cap_bytes(2500))
        self.assertEqual(ready.reason, "bounded ramp")

    def test_recovery_tolerance_is_at_most_one_second(self):
        for now, ready in ((178.999, False), (179, True), (180, True)):
            with self.subTest(now=now):
                self.policy.reset()
                for previous in (0, 60, 120):
                    self.decide(now=previous)
                decision = self.decide(now=now)
                self.assertEqual(decision.upload_bytes > cap_bytes(2500), ready)

    def test_recovery_tolerance_does_not_bypass_data_usage_or_utilization_checks(self):
        for total, own, average in ((40, None, 2_000_000), (40, 20, None),
                                   (40, 20, 1_000_000), (75, 20, 2_000_000),
                                   (80, 20, 2_000_000)):
            with self.subTest(total=total, own=own, average=average):
                self.policy.reset()
                for previous in (0, 60, 120):
                    self.decide(now=previous)
                decision = self.decide(total=total, own=own, average=average, now=179.991)
                self.assertLessEqual(decision.upload_bytes, cap_bytes(2500))

    def test_duplicate_sample_cannot_release_a_hold_within_tolerance(self):
        for now in (0, 60, 120):
            self.decide(now=now)
        decision = self.policy.decide(Sample(1120, 40, 20), cap_bytes(2500),
                                      UploadWindow(2_000_000, 60, 60), 179.991)
        self.assertEqual(decision.upload_bytes, cap_bytes(2500))
        self.assertEqual(decision.reason, "no new sample")

    def test_unapplied_shadow_proposals_do_not_build_a_fictional_cap(self):
        decisions = [self.decide(now=now) for now in (0, 60, 120, 180, 240)]
        self.assertEqual(decisions[-1].upload_bytes, decisions[-2].upload_bytes)

    def test_emergency_overrides_any_own_credit_or_missing_telemetry(self):
        for own, average in ((79, 8_000_000), (None, None), (0, 0)):
            self.policy.reset()
            decision = self.decide(total=80, own=own, average=average)
            self.assertEqual(decision.upload_bytes, cap_bytes(10))
            self.assertIn("emergency", decision.reason)

    def test_above_target_reduces_immediately_even_if_previous_upload_exceeded_cap(self):
        decision = self.decide(total=76, own=30, average=3_000_000, current=cap_bytes(1000))
        self.assertLess(decision.upload_bytes, cap_bytes(1000))

    def test_missing_own_or_window_cannot_raise_cap(self):
        for own, average in ((None, 2_000_000), (20, None)):
            self.policy.reset()
            for now in (0, 60, 120, 180, 240):
                decision = self.decide(own=own, average=average, current=cap_bytes(100), now=now)
            self.assertEqual(decision.credited_percent, 0)
            self.assertEqual(decision.upload_bytes, cap_bytes(100))
            self.assertIn("unavailable", decision.reason)

    def test_personal_uplink_ceiling_and_small_steps(self):
        self.policy = AdaptivePolicy(replace(self.settings, own_connection_mbps=40), TierSettings())
        decision = self.decide(total=20, current=0)
        self.assertLessEqual(decision.upload_bytes, 4_500_000)
        self.assertEqual(decision.upload_bytes % 1024, 0)

    def test_zero_headroom_still_returns_requested_emergency_floor(self):
        decision = self.decide(total=79, own=0, average=0)
        self.assertEqual(decision.upload_bytes, cap_bytes(10))

    def test_logged_low_upload_sequence_can_leave_emergency_after_recovery(self):
        emergency = self.decide(total=88.03, own=20.84, average=2.16 * 1024**2,
                                current=int(3.67 * 1024**2), now=0)
        self.assertEqual(emergency.upload_bytes, cap_bytes(10))
        readings = ((60, 28.20, 8.50, 414.23), (120, 26.58, 0.61, 4.84),
                    (180, 44.64, 0.43, 4.66), (238.99, 34.17, 0.57, 4.19))
        for now, total, own, kibps in readings:
            decision = self.decide(total=total, own=own, average=kibps * 1024,
                                   current=emergency.upload_bytes, now=now)
            self.assertEqual(decision.upload_bytes, emergency.upload_bytes)
            self.assertIn("waiting", decision.reason)
        recovered = self.decide(total=43.63, own=0.71, average=4.44 * 1024,
                                current=emergency.upload_bytes, now=300)
        self.assertGreater(recovered.upload_bytes, emergency.upload_bytes)
        self.assertLessEqual(recovered.upload_bytes - emergency.upload_bytes, 500_000)
        self.assertLessEqual(recovered.upload_bytes, recovered.budget_bytes)
        self.assertIn("emergency recovery", recovered.reason)
        ordinary = self.decide(total=14.37, own=0.38, average=4.13 * 1024,
                               current=recovered.upload_bytes, now=360)
        self.assertEqual(ordinary.upload_bytes, recovered.upload_bytes)
        self.assertIn("not substantially used", ordinary.reason)

    def test_emergency_release_exemption_uses_configured_quantized_cap(self):
        self.policy = AdaptivePolicy(self.settings, TierSettings(emergency_upload_kbps=20))
        current = cap_bytes(20)
        for now in (0, 60, 120):
            decision = self.decide(average=0, current=current, now=now)
            self.assertEqual(decision.upload_bytes, current)
        decision = self.decide(average=0, current=current, now=180)
        self.assertGreater(decision.upload_bytes, current)

    def test_emergency_escape_still_requires_own_window_safe_utilization_and_headroom(self):
        current = cap_bytes(10)
        for total, own, average in ((40, None, 0), (40, 1, None), (75, 1, 0),
                                    (80, 1, 0), (74.99, 0, 0)):
            self.policy.reset()
            for now in (0, 60, 120, 180, 240):
                decision = self.decide(total=total, own=own, average=average, current=current, now=now)
            with self.subTest(total=total, own=own, average=average):
                self.assertEqual(decision.upload_bytes, current)

    def test_emergency_escape_does_not_exempt_an_external_lower_cap(self):
        for now in (0, 60, 120, 180, 240):
            decision = self.decide(average=0, current=1024, now=now)
        self.assertEqual(decision.upload_bytes, 1024)
        self.assertIn("not substantially used", decision.reason)

    def test_recent_background_peak_does_not_disappear_when_upload_changes(self):
        first = self.decide(total=70, own=2, average=200_000, current=cap_bytes(600))
        second = self.decide(total=40, own=2, average=200_000, current=cap_bytes(600), now=60)
        self.assertEqual(first.background_percent, second.background_percent)
        self.assertEqual(first.budget_bytes, second.budget_bytes)
        for now in (120, 180, 240):
            second = self.decide(total=40, own=2, average=200_000, current=cap_bytes(600), now=now)
        self.assertEqual(second.background_percent, 38)

    def test_duplicates_and_observation_gaps_cannot_release_a_hold(self):
        self.decide(now=0)
        duplicate = self.decide(now=0)
        self.assertEqual(duplicate.reason, "no new sample")
        skipped = self.decide(now=180)
        self.assertEqual(skipped.upload_bytes, cap_bytes(2500))
        self.assertIn("180s remaining", skipped.reason)

    def test_emergency_and_external_cap_changes_restart_recovery(self):
        self.decide(now=0)
        self.decide(total=80, now=60)
        decision = self.decide(current=cap_bytes(10), now=120)
        self.assertIn("180s remaining", decision.reason)
        self.decide(current=cap_bytes(10), now=180)
        decision = self.decide(current=cap_bytes(100), now=240)
        self.assertIn("180s remaining", decision.reason)

    def test_headroom_limits_ramp_to_a_quarter_of_remaining_budget(self):
        for now in (0, 60, 120, 180):
            decision = self.decide(total=50, own=0, average=2_000_000,
                                   current=cap_bytes(2400), now=now)
        self.assertLessEqual(decision.upload_bytes - cap_bytes(2400),
                             (decision.budget_bytes - cap_bytes(2400)) * 0.25)

    def test_cautious_profile_uses_lower_target_for_budget_and_reduction(self):
        profile = AdaptiveProfile(70, 250, 0.125)
        decision = self.policy.decide(Sample(1000, 20, 0), 0, None, 0,
                                      node_capacity_mbps=64, profile=profile)
        self.assertEqual(decision.budget_bytes, cap_bytes(4000))
        self.assertGreater(decision.upload_bytes, cap_bytes(300))
        self.policy.reset()
        decision = self.policy.decide(Sample(1000, 72, 30), cap_bytes(2500),
                                      UploadWindow(3_000_000, 60, 60), 0, profile=profile)
        self.assertLess(decision.upload_bytes, cap_bytes(2500))
        self.assertIn("above soft target", decision.reason)

    def test_cautious_ramp_obeys_absolute_and_headroom_bounds(self):
        profile = AdaptiveProfile(70, 250, 0.125)
        for total, own, current in ((40, 20, cap_bytes(2500)), (42, 0, cap_bytes(2000))):
            self.policy.reset()
            for now in (0, 60, 120, 180):
                decision = self.policy.decide(Sample(1000 + now, total, own), current,
                                              UploadWindow(2_450_000, 60, 60), now, profile=profile)
            with self.subTest(total=total):
                self.assertGreater(decision.upload_bytes, current)
                self.assertLessEqual(decision.upload_bytes - current, 250_000)
                self.assertLessEqual(decision.upload_bytes - current,
                                     (decision.budget_bytes - current) * 0.125)

    def test_profile_never_relaxes_stricter_custom_normal_settings(self):
        self.policy = AdaptivePolicy(replace(self.settings, target_percent=65, ramp_upload_kbps=100,
                                             ramp_headroom_fraction=0.1), TierSettings())
        profile = AdaptiveProfile(70, 250, 0.125)
        current = cap_bytes(2000)
        for now in (0, 60, 120, 180):
            decision = self.policy.decide(Sample(1000 + now, 40, 20), current,
                                          UploadWindow(2_450_000, 60, 60), now, profile=profile)
        self.assertEqual(decision.budget_bytes, cap_bytes(4500))
        self.assertLessEqual(decision.upload_bytes - current, 100_000)

    def test_duplicate_sample_can_reduce_for_new_profile_but_cannot_increase(self):
        sample = Sample(1000, 50, 0)
        self.policy.decide(sample, cap_bytes(2500), None, 0)
        reduced = self.policy.decide(sample, cap_bytes(2500), None, 60,
                                     profile=AdaptiveProfile(70, 250, 0.125))
        self.assertEqual(reduced.upload_bytes, cap_bytes(2000))
        relaxed = self.policy.decide(sample, reduced.upload_bytes, None, 120)
        self.assertEqual(relaxed.upload_bytes, reduced.upload_bytes)
