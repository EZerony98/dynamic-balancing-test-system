"""Known answers for coupled calibration, physical angle readout, and rejection."""

from copy import deepcopy
from dataclasses import replace
import unittest

import numpy as np

from models.dual_plane_balance import SynchronousResponse
from models.piezo_balance import Piezo1XResult, PiezoSettings, PiezoSideResult
from models.sensors import LABJACK_IEPE, sensor_profiles_from_config
from services.dual_plane_balance import (
    METHOD, SCHEMA_VERSION, build_calibration, calibration_metadata, capture_setup,
    correction_angle, load_calibration, solve_correction, synchronous_response,
)
from services.rotor_indexing import removal_job


class DualPlaneCorrectionTest(unittest.TestCase):
    def setUp(self):
        self.matrix = np.array([[.02+.009j, .005-.007j], [-.006+.003j, .019-.01j]])
        self.baseline = np.array([.035+.013j, .027-.009j])
        self.setup = capture_setup(
            {"channels": {}, "optical_edge": "falling"},
            sensor_profiles_from_config(), PiezoSettings(), "T7-FIXTURE", 30000.0,
        )
        self.records = {
            "baseline": self.record(self.baseline, 0, mass=0, radius=0),
            "left_trial": self.record(self.baseline + self.matrix[:, 0], 1),
            "right_trial": self.record(self.baseline + 2 * self.matrix[:, 1], 2, radius=20),
        }

    def record(self, values, index, mass=.1, radius=10):
        return {
            "run_id": "run-%d" % index,
            "setup": deepcopy(self.setup),
            "rpm": 9000,
            "trial_mass_g": mass,
            "trial_radius_mm": radius,
            "synchronous_vector_v": np.column_stack((values.real, values.imag)).tolist(),
            "noise_v": [0.0001, 0.0001],
        }

    def test_cross_coupled_solution_uses_current_response_and_formal_radii(self):
        calibration = build_calibration(self.records, (0, 40), "ccw")
        np.testing.assert_allclose(calibration.coefficients, self.matrix)
        self.assertEqual(calibration.radius_mm, (10.0, 40.0))
        expected = np.array([.45, .62]) * np.exp(1j * np.deg2rad([35, 235]))
        voltage = -self.matrix @ expected
        reading = SynchronousResponse(9000, tuple(voltage), (.0001, .0001))
        result = solve_correction(calibration, reading, self.setup)
        self.assertAlmostEqual(result.left.mass_mg, 45)
        self.assertAlmostEqual(result.right.mass_mg, 15.5)
        self.assertAlmostEqual(correction_angle(result.left, "ccw", "ccw", False), 35)
        self.assertAlmostEqual(correction_angle(result.right, "ccw", "cw", False), 125)
        self.assertAlmostEqual(correction_angle(result.left, "ccw", "cw", True), 145)
        reconstructed = np.array([plane.magnitude_gmm * np.exp(
            1j * np.deg2rad(plane.addition_angle_along_rotation)
        ) for plane in (result.left, result.right)])
        np.testing.assert_allclose(voltage + self.matrix @ reconstructed, 0, atol=1e-12)

    def test_inconsistent_or_unusable_trials_are_rejected(self):
        for key, value, reason in (
            ("rpm", 9300, "转速"),
            ("setup", {"serial": "OTHER"}, "参数不同"),
            ("run_id", "run-1", "独立"),
            ("synchronous_vector_v", self.records["baseline"]["synchronous_vector_v"], "噪声"),
            ("synchronous_vector_v", self.records["left_trial"]["synchronous_vector_v"], "难以区分"),
            ("trial_radius_mm", 0, "正的有限数"),
        ):
            with self.subTest(reason=reason):
                records = deepcopy(self.records)
                records["right_trial"][key] = value
                with self.assertRaisesRegex(ValueError, reason):
                    build_calibration(records, (0, 0), "cw")

    def test_legacy_or_tampered_saved_matrix_is_not_used(self):
        calibration = build_calibration(self.records, (0, 40), "cw")
        payload = {
            "schema_version": SCHEMA_VERSION, "method": METHOD, "state": "calibrated",
            "calibration": calibration_metadata(calibration), "records": self.records,
        }
        self.assertEqual(load_calibration(payload), calibration)
        with self.assertRaisesRegex(ValueError, "旧版"):
            load_calibration(dict(payload, schema_version=2, state="captured"))
        payload["calibration"]["coefficients_v_per_gmm"][0][0][0] += .001
        with self.assertRaisesRegex(ValueError, "与试重矢量不一致"):
            load_calibration(payload)

    def test_v3_archive_without_normalization_keeps_the_original_matrix_and_solution(self):
        records = deepcopy(self.records)
        records["left_trial"]["rpm"] = 9075
        old_calibration = build_calibration(records, (0, 40), "cw", speed_normalized=False)
        old_metadata = calibration_metadata(old_calibration)
        old_metadata.pop("speed_normalized")
        old_metadata.pop("trial_warnings")
        loaded = load_calibration({
            "schema_version": SCHEMA_VERSION, "method": METHOD, "state": "calibrated",
            "calibration": old_metadata, "records": records,
        })
        self.assertFalse(loaded.speed_normalized)
        np.testing.assert_allclose(loaded.coefficients, self.matrix, atol=1e-14)
        response = SynchronousResponse(9400, tuple(-self.matrix @ [0.45, .62]), (.0001, .0001))
        self.assertAlmostEqual(solve_correction(loaded, response, self.setup).left.mass_mg, 45)

    def test_opt_in_speed_scaling_normalizes_trial_and_production_vectors(self):
        records = deepcopy(self.records)
        for key, rpm in (("left_trial", 8850), ("right_trial", 9150)):
            records[key]["rpm"] = rpm
            records[key]["synchronous_vector_v"] = (
                np.asarray(records[key]["synchronous_vector_v"]) * (rpm / 9000) ** 2
            ).tolist()
        calibration = build_calibration(records, (0, 40), "cw", speed_normalized=True)
        self.assertTrue(calibration.speed_normalized)
        np.testing.assert_allclose(calibration.coefficients, self.matrix, atol=1e-14)
        loaded = load_calibration({
            "schema_version": SCHEMA_VERSION, "method": METHOD, "state": "calibrated",
            "calibration": calibration_metadata(calibration), "records": records,
        })
        self.assertEqual(loaded, calibration)
        target = np.array([.45, .62]) * np.exp(1j * np.deg2rad([35, 235]))
        for rpm in (8550, 9000, 9450):
            with self.subTest(rpm=rpm):
                voltage = -self.matrix @ target * (rpm / 9000) ** 2
                response = SynchronousResponse(rpm, tuple(voltage), (.0001, .0001))
                actual = solve_correction(loaded, response, self.setup)
                self.assertAlmostEqual(actual.left.mass_mg, 45, delta=.045)
                self.assertAlmostEqual(actual.right.mass_mg, 15.5, delta=.0155)
                self.assertAlmostEqual(actual.right.addition_angle_along_rotation, 235)
        with self.assertRaisesRegex(ValueError, "不在标定转速"):
            solve_correction(loaded, replace(response, rpm=9451), self.setup)

    def test_weak_relative_increment_warns_without_weakening_hard_checks(self):
        baseline = np.array([.20 + .05j, .07 - .02j])
        left_increment = np.array([.023 + .004j, .0002])
        right_increment = np.array([.004 + .003j, .045 - .01j])
        records = {
            "baseline": self.record(baseline, 0, mass=0, radius=0),
            "left_trial": self.record(baseline + left_increment, 1),
            "right_trial": self.record(baseline + right_increment, 2),
        }
        calibration = build_calibration(records, (0, 0), "cw")
        self.assertIn("左面试重：同侧矢量变化仅为基线的", calibration.trial_warnings[0])
        self.assertIn("交叉项需复核", calibration.trial_warnings[1])
        np.testing.assert_allclose(calibration.coefficients, np.column_stack(
            (left_increment, right_increment)
        ))
        records["left_trial"]["noise_v"] = [.02, .02]
        with self.assertRaisesRegex(ValueError, "未明显超过噪声"):
            build_calibration(records, (0, 0), "cw")

    def test_production_speed_range_is_configurable_and_setup_still_matters(self):
        calibration = build_calibration(self.records, (0, 0), "cw")
        reading = SynchronousResponse(9000, tuple(-self.matrix @ [0.5, 0.3]), (.0001, .0001))
        with self.assertRaisesRegex(ValueError, "与标定不一致"):
            solve_correction(calibration, reading, dict(self.setup, serial="OTHER"))
        boundary = solve_correction(calibration, replace(reading, rpm=9450), self.setup, for_display=True)
        self.assertEqual(boundary.rpm, 9450)
        self.assertFalse(boundary.preview_only)
        with self.assertRaisesRegex(ValueError, "不在标定转速.*±5%"):
            solve_correction(calibration, replace(reading, rpm=8303), self.setup)
        within = solve_correction(
            calibration, replace(reading, rpm=8303), self.setup, speed_tolerance=.15, for_display=True,
        )
        self.assertEqual(within.rpm, 8303)
        self.assertFalse(within.preview_only)

    def test_speed_mismatch_displays_both_planes_but_cannot_be_used_for_positioning(self):
        target = np.array([.45, .62]) * np.exp(1j * np.deg2rad([35, 235]))
        for normalized in (False, True):
            calibration = build_calibration(self.records, (0, 40), "cw", speed_normalized=normalized)
            for rpm in (8303, 11700):
                with self.subTest(rpm=rpm, normalized=normalized):
                    scale = (rpm / calibration.reference_rpm) ** 2 if normalized else 1.0
                    reading = SynchronousResponse(rpm, tuple((-self.matrix @ target) * scale), (.0001, .0001))
                    with self.assertRaisesRegex(ValueError, "不在标定转速"):
                        solve_correction(calibration, reading, self.setup)
                    result = solve_correction(calibration, reading, self.setup, for_display=True)
                    self.assertTrue(result.preview_only)
                    self.assertEqual(result.preview_label, "转速超差估算")
                    self.assertIn("%d RPM 不在标定转速 9000 RPM" % rpm, result.speed_reason)
                    self.assertAlmostEqual(result.left.mass_mg, 45)
                    self.assertAlmostEqual(result.right.mass_mg, 15.5)
                    for plane, angle in ((result.left, 215), (result.right, 55)):
                        self.assertIsNone(correction_angle(plane, "cw", "cw", True))
                        self.assertAlmostEqual(correction_angle(plane, "cw", "cw", True, for_display=True), angle)
                    with self.assertRaisesRegex(ValueError, "转速超差.*不能用于去重定位"):
                        removal_job("SN", "M1", "cw", result)

    def test_extrapolated_correction_keeps_both_masses_and_angles(self):
        calibration = build_calibration(self.records, (0, 0), "cw")
        expected = np.array([3.3j, -0.3])
        reading = SynchronousResponse(9000, tuple(-self.matrix @ expected), (.0001, .0001))
        result = solve_correction(calibration, reading, self.setup)
        self.assertAlmostEqual(result.left.mass_mg, 330)
        self.assertAlmostEqual(result.left.addition_angle_along_rotation, 90)
        self.assertAlmostEqual(result.left.trial_multiple, 3.3)
        self.assertTrue(result.left.outside_trial_range)
        self.assertAlmostEqual(result.right.mass_mg, 15)
        self.assertFalse(result.right.outside_trial_range)
        self.assertTrue(result.outside_trial_range)

    def test_saved_calibration_keeps_its_trial_speed_tolerance(self):
        records = deepcopy(self.records)
        records["right_trial"]["rpm"] = 9350
        calibration = build_calibration(records, (0, 0), "cw", trial_speed_tolerance=.05)
        payload = {
            "schema_version": SCHEMA_VERSION, "method": METHOD, "state": "calibrated",
            "calibration": calibration_metadata(calibration), "records": records,
        }
        self.assertEqual(load_calibration(payload), calibration)
        self.assertEqual(calibration.reference_rpm, 9000)
        payload["calibration"].pop("trial_speed_tolerance")
        with self.assertRaisesRegex(ValueError, "试重基线转速"):
            load_calibration(payload)
        payload["records"] = self.records
        compatible = load_calibration(payload)
        self.assertEqual(compatible.trial_speed_tolerance, .02)

    def test_only_quality_gated_shaft_vector_is_eligible(self):
        side = PiezoSideResult(valid=True, amplitude_v=.02, snr=20, shaft_vector_v=(.02, 0))
        result = Piezo1XResult(
            shaft_angle_synchronous=True, left=side, right=side,
            synchronous_reference_hz=150, reference_edge_count=300,
        )
        settings = replace(PiezoSettings(), rpm_variation_limit=.05)
        jitter = replace(result, synchronous_period_variation=.034, rpm_variation=.030)
        self.assertEqual(synchronous_response(jitter, settings).voltage, (.02+0j, .02+0j))
        for bad, reason in (
            (replace(result, preview_only=True), "未建立双路"),
            (replace(result, shaft_angle_synchronous=False), "同步质量"),
            (replace(result, reference_edge_count=0), "同步边沿"),
            (replace(result, synchronous_period_variation=.06), "同步周期"),
            (replace(result, rpm_variation=.06), "窗内转频"),
            (replace(result, left=replace(side, shaft_vector_v=(.002, 0))), "信噪比"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                synchronous_response(bad, settings)

    def test_quiet_trial_snapshot_is_not_a_production_correction(self):
        quiet = PiezoSideResult(preview=True, shaft_vector_v=(0, 0), noise_floor_v=.0001)
        result = Piezo1XResult(
            preview_only=True, synchronous_fit_valid=True, synchronous_reference_hz=150,
            reference_edge_count=300, left=quiet, right=quiet,
        )
        reading = synchronous_response(result, PiezoSettings(), for_trial=True)
        self.assertEqual(reading.voltage, (0j, 0j))
        self.assertEqual(reading.weak_sides, ("left", "right"))
        with self.assertRaisesRegex(ValueError, "信噪比不足"):
            synchronous_response(result, PiezoSettings())
        with self.assertRaisesRegex(ValueError, "同步质量"):
            synchronous_response(replace(result, synchronous_fit_valid=False), PiezoSettings(), for_trial=True)

    def test_production_sync_threshold_is_independent_of_the_spectrum_and_trial(self):
        def side(snr):
            return PiezoSideResult(
                valid=True, amplitude_v=snr * .001, snr=snr,
                shaft_vector_v=(snr * .001, 0.0), noise_floor_v=.001,
            )

        result = Piezo1XResult(
            synchronous_fit_valid=True, shaft_angle_synchronous=True, synchronous_reference_hz=150,
            reference_edge_count=300, left=side(2.98), right=side(2.50),
        )
        settings = PiezoSettings(minimum_snr=1.0)
        self.assertEqual(settings.effective_correction_minimum_snr, 3.0)
        self.assertEqual(replace(settings, minimum_snr=6).effective_correction_minimum_snr, 6)
        with self.assertRaisesRegex(ValueError, "同步 2.98/3.00"):
            synchronous_response(result, settings)
        low = replace(settings, correction_minimum_snr=2.4)
        low.validate()
        self.assertFalse(synchronous_response(result, low).weak_sides)
        self.assertEqual(synchronous_response(result, low, for_trial=True).weak_sides, ("left", "right"))
        with self.assertRaisesRegex(ValueError, "信噪比不足"):
            synchronous_response(replace(result, left=replace(result.left, valid=False)), low)
        for invalid in (.99, 1001, float("nan"), True):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "校正最低同步信噪比"):
                replace(settings, correction_minimum_snr=invalid).validate()

    def test_weak_synchronized_estimate_displays_numbers_but_never_becomes_a_removal_job(self):
        calibration = build_calibration(self.records, (0, 40), "cw")
        expected = np.array([.004, .008]) * np.exp(1j * np.deg2rad([35, 235]))
        voltage = -self.matrix @ expected

        def side(value):
            return PiezoSideResult(preview=True, shaft_vector_v=(value.real, value.imag), noise_floor_v=.001)

        result = Piezo1XResult(
            preview_only=True, synchronous_fit_valid=True, synchronous_reference_hz=150,
            reference_edge_count=300, left=side(voltage[0]), right=side(voltage[1]),
        )
        settings = PiezoSettings()
        reading = synchronous_response(result, settings, for_display=True)
        with self.assertRaisesRegex(ValueError, "信噪比不足"):
            solve_correction(calibration, reading, self.setup)
        estimate = solve_correction(calibration, reading, self.setup, for_display=True)
        self.assertTrue(estimate.preview_only)
        self.assertAlmostEqual(estimate.left.mass_mg, .4)
        self.assertAlmostEqual(estimate.right.mass_mg, .2)
        self.assertIsNone(correction_angle(estimate.left, "cw", "cw", True))
        self.assertAlmostEqual(correction_angle(estimate.left, "cw", "cw", True, for_display=True), 215)
        with self.assertRaisesRegex(ValueError, "不能用于去重定位"):
            removal_job("SN", "M1", "cw", estimate)
        with self.assertRaisesRegex(ValueError, "同步质量"):
            synchronous_response(replace(result, synchronous_fit_valid=False), settings, for_display=True)
        both = solve_correction(calibration, replace(reading, rpm=8303), self.setup, for_display=True)
        self.assertTrue(both.preview_only)
        self.assertEqual(both.preview_label, "转速超差／弱信号估算")
        self.assertEqual(both.weak_reason, estimate.weak_reason)
        self.assertIn("不在标定转速", both.speed_reason)
        with self.assertRaisesRegex(ValueError, "与标定不一致"):
            solve_correction(calibration, reading, {"serial": "OTHER"}, for_display=True)

    def test_tiny_nonzero_angle_is_available_for_display_but_exact_zero_has_no_angle(self):
        calibration = build_calibration(self.records, (0, 40), "cw")
        expected = np.array([1e-6j, -1e-6])
        reading = SynchronousResponse(9000, tuple(-self.matrix @ expected), (1e-12, 1e-12))
        tiny = solve_correction(calibration, reading, self.setup)
        self.assertAlmostEqual(tiny.left.mass_mg, .0001)
        self.assertIsNone(tiny.left.addition_angle_along_rotation)
        self.assertAlmostEqual(correction_angle(tiny.left, "cw", "cw", False, for_display=True), 90)
        zero = solve_correction(calibration, replace(reading, voltage=(0j, 0j)), self.setup)
        self.assertEqual(zero.left.mass_mg, 0)
        self.assertIsNone(correction_angle(zero.left, "cw", "cw", False, for_display=True))

    def test_setup_disallows_ni_and_multi_pulse_angles(self):
        settings = PiezoSettings()
        for invalid_right in (
            {"sensor_type": "disabled"},
            {"sensor_type": "accelerometer", "sensitivity_mv_per_g": 10},
        ):
            with self.assertRaisesRegex(ValueError, "同一台 LabJack T7"):
                capture_setup(
                    {"channels": {}},
                    sensor_profiles_from_config({"right": invalid_right}),
                    settings, "T7", 30000,
                )
        with self.assertRaisesRegex(ValueError, "PPR=1"):
            capture_setup(
                {"channels": {}}, sensor_profiles_from_config(), replace(settings, ppr=4),
                "T7", 30000,
            )

    def test_a1001_setup_does_not_reuse_piezo_or_changed_sensitivity_calibration(self):
        profile = dict(sensor_type="accelerometer", input_source=LABJACK_IEPE,
                       model="PCB 352B + A1001", sensitivity_mv_per_g=1000)
        settings = PiezoSettings()
        device = {"channels": {}}
        setup = capture_setup(device, sensor_profiles_from_config(
            {"left": profile, "right": profile}), settings, "T7-FIXTURE", 30000)
        self.assertNotEqual(setup, self.setup)
        records = {stage: dict(record, setup=setup) for stage, record in self.records.items()}
        calibration = build_calibration(records, (10, 10), "cw")
        reading = SynchronousResponse(9000, tuple(-self.matrix @ [.25, .5]), (.0001, .0001))
        self.assertAlmostEqual(solve_correction(calibration, reading, setup).left.mass_mg, 25)
        updated = capture_setup(device, sensor_profiles_from_config({
            "left": dict(profile, sensitivity_mv_per_g=1015),
            "right": profile,
        }), settings, "T7-FIXTURE", 30000)
        for mismatch in (self.setup, updated):
            with self.assertRaisesRegex(ValueError, "与标定不一致"):
                solve_correction(calibration, reading, mismatch)
