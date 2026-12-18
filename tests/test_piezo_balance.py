"""Dual amplified-piezo analysis, independent from retired laser calibration."""

import csv
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from models.data import Metrics, PiezoChunk
from models.piezo_balance import PiezoSettings, PiezoSpectrumAnalysis
from models.sensors import LABJACK_IEPE, SensorProfile, sensor_profiles_from_config
from services.piezo_balance import DualPiezoAnalyzer
from services.dual_plane_balance import synchronous_response
from services.export_service import ExportService
from services.piezo_record_service import PiezoRecordService


class DualPiezoAnalyzerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rate = 4000
        self.settings = PiezoSettings(window_seconds=2, interchannel_delay_us=8)
        self.analyzer = DualPiezoAnalyzer(self.settings)

    def run_window(
        self, left: np.ndarray, right: np.ndarray, pulse_hz=150,
        reference: np.ndarray = None,
    ):
        result = None
        frequencies = (np.repeat(float(pulse_hz), len(left) // 200)
                       if np.isscalar(pulse_hz) else pulse_hz)
        for index, start in enumerate(range(0, len(left), 200)):
            result = self.analyzer.update(PiezoChunk(
                channels={"left": left[start:start + 200],
                          "right": right[start:start + 200]},
                reference_state=(
                    reference[start:start + 200]
                    if reference is not None else np.array([])
                ),
                scan_rate=self.rate, start_sample=start), frequencies[index])
        return result

    def test_common_one_x_amplitudes_and_relative_electrical_phase(self) -> None:
        t = np.arange(self.rate * 2) / self.rate
        left = .02 * np.cos(2 * np.pi * 150 * t) + .4 * np.cos(2 * np.pi * 50 * t)
        right = .03 * np.cos(2 * np.pi * 150 * (t + 8e-6) + np.deg2rad(60))
        result = self.run_window(left, right)
        self.assertAlmostEqual(result.frequency_hz, 150, delta=.03)
        self.assertAlmostEqual(result.left.amplitude_v, .02, delta=.0002)
        self.assertAlmostEqual(result.right.amplitude_v, .03, delta=.0002)
        self.assertAlmostEqual(result.relative_phase_degrees, 60, delta=.2)
        self.assertNotIn("g·mm", result.status)
        self.assertIn("未建立同步转子零位", result.status)

    def test_sample_aligned_fio3_produces_two_optical_relative_angles(self) -> None:
        frequency = 125.0
        count = self.rate * 2
        period_samples = int(self.rate / frequency)
        first_edge = 16
        edge_time = (first_edge - 0.5) / self.rate
        time_axis = np.arange(count) / self.rate
        left_phase = 32.0
        right_phase = 107.0
        left = .02 * np.cos(
            2 * np.pi * frequency * (time_axis - edge_time)
            + np.deg2rad(left_phase)
        )
        right = .03 * np.cos(
            2 * np.pi * frequency * (time_axis - edge_time)
            + np.deg2rad(right_phase)
        )
        reference = np.ones(count)
        for edge in range(first_edge, count, period_samples):
            reference[edge:edge + 4] = 0.0
        result = self.run_window(
            left, right, pulse_hz=frequency, reference=reference
        )
        self.assertTrue(result.shaft_angle_synchronous)
        self.assertAlmostEqual(result.synchronous_reference_hz, frequency, places=6)
        self.assertGreater(result.reference_edge_count, 200)
        # Test fixture has no sequential-channel delay. Remove production
        # defaults so the known phases are recovered exactly.
        # (Re-run through an analyzer configured for zero delay.)
        zero_delay = PiezoSettings(
            window_seconds=2, interchannel_delay_us=0,
            reference_channel_delay_us=0,
        )
        self.analyzer = DualPiezoAnalyzer(zero_delay)
        result = self.run_window(
            left, right, pulse_hz=frequency, reference=reference
        )
        self.assertAlmostEqual(result.left.shaft_phase_degrees, left_phase, delta=.3)
        self.assertAlmostEqual(result.right.shaft_phase_degrees, right_phase, delta=.3)
        self.assertAlmostEqual(
            complex(*result.left.shaft_vector_v),
            .02 * np.exp(1j * np.deg2rad(left_phase)), places=7,
        )
        self.assertAlmostEqual(
            complex(*result.right.shaft_vector_v),
            .03 * np.exp(1j * np.deg2rad(right_phase)), places=7,
        )
        self.assertAlmostEqual(result.relative_phase_degrees, 75.0, delta=.3)
        self.assertIn("FIO3 下降沿为 0°", result.status)

    def test_synchronous_edges_take_priority_over_bad_ef_snapshot(self) -> None:
        frequency = 125.0
        count = self.rate * 2
        axis = np.arange(count) / self.rate
        wave = .02 * np.cos(2 * np.pi * frequency * axis)
        reference = np.ones(count)
        for edge in range(16, count, int(self.rate / frequency)):
            reference[edge:edge + 4] = 0.0
        # The command-response snapshot is deliberately outside the configured
        # search range. Sample-aligned FIO3 is the authoritative reference.
        result = self.run_window(
            wave, wave, pulse_hz=500.0, reference=reference
        )
        self.assertTrue(result.left.valid)
        self.assertTrue(result.shaft_angle_synchronous)
        self.assertAlmostEqual(result.reference_hz, frequency, places=6)
        self.assertAlmostEqual(result.rpm, 7500.0, places=3)

    def test_dual_352b_keeps_absolute_phase_and_converts_voltage_once(self) -> None:
        profile = dict(sensor_type="accelerometer", input_source=LABJACK_IEPE,
                       model="PCB 352B + A1001", sensitivity_mv_per_g=1000, display_unit="g")
        profiles = {"left": profile, "right": profile}
        settings = PiezoSettings(
            window_seconds=2, interchannel_delay_us=0, reference_channel_delay_us=0,
        )
        self.analyzer = DualPiezoAnalyzer(settings, sensor_profiles=profiles)
        frequency = 125.0
        count = self.rate * 2
        phase = 2 * np.pi * frequency * (np.arange(count) - 15.5) / self.rate
        reference = np.ones(count)
        for edge in range(16, count, int(self.rate / frequency)):
            reference[edge:edge + 4] = 0
        result = self.run_window(.4 * np.cos(phase + np.deg2rad(32)),
                                 .7 * np.cos(phase + np.deg2rad(107)),
                                 pulse_hz=frequency, reference=reference)
        reading = synchronous_response(result, settings, for_trial=True)
        self.assertAlmostEqual(reading.rpm, 7500.0)
        self.assertAlmostEqual(result.left.shaft_phase_degrees, 32.0, delta=.3)
        self.assertAlmostEqual(result.right.shaft_phase_degrees, 107.0, delta=.3)
        profiles = sensor_profiles_from_config(profiles)
        self.assertAlmostEqual(profiles["left"].convert_amplitude(abs(reading.voltage[0])), .4)
        self.assertAlmostEqual(profiles["right"].convert_amplitude(abs(reading.voltage[1])), .7)

    def test_quiet_baseline_fit_needs_synchronous_tach_not_a_visible_peak(self) -> None:
        count = self.rate * 2
        reference = np.ones(count)
        for edge in range(16, count, 32):
            reference[edge:edge + 4] = 0.0
        left = np.zeros(count)
        right = .02 * np.cos(2 * np.pi * 125.0 * np.arange(count) / self.rate)
        result = self.run_window(left, right, pulse_hz=125.0, reference=reference)
        self.assertTrue(result.synchronous_fit_valid)
        self.assertFalse(result.shaft_angle_synchronous)
        self.assertIsNone(result.left.shaft_phase_degrees)
        reading = synchronous_response(result, self.settings, for_trial=True)
        self.assertEqual(reading.weak_sides, ("left",))
        self.assertEqual(reading.voltage[0], 0)
        self.assertGreater(reading.noise_v[0], 0)
        self.assertAlmostEqual(abs(reading.voltage[1]), .02, delta=.001)
        with self.assertRaisesRegex(ValueError, "左路 1X 信噪比不足"):
            synchronous_response(result, self.settings)
        estimate = synchronous_response(result, self.settings, for_display=True)
        self.assertEqual(estimate.voltage, reading.voltage)
        self.assertEqual(estimate.weak_sides, ("left",))

    def test_one_missing_reference_is_held_but_continuous_loss_clears_result(self) -> None:
        t = np.arange(self.rate * 2) / self.rate
        wave = .02 * np.cos(2 * np.pi * 150 * t)
        self.assertTrue(self.run_window(wave, wave).left.valid)
        for index in range(self.settings.max_bad_reference_updates):
            held = self.analyzer.update(PiezoChunk(
                channels={"left": wave[:200], "right": wave[:200]},
                scan_rate=self.rate, start_sample=len(wave) + index * 200), 0)
            self.assertIsNone(held)
        lost = self.analyzer.update(PiezoChunk(
            channels={"left": wave[:200], "right": wave[:200]},
            scan_rate=self.rate,
            start_sample=len(wave) + self.settings.max_bad_reference_updates * 200), 0)
        self.assertFalse(lost.left.valid)
        self.assertIsNone(lost.relative_phase_degrees)
        self.assertIn("连续", lost.status)
        self.assertIn("作废", lost.status)

    def test_saturation_and_missing_samples_invalidate_both_channels(self) -> None:
        for invalid in (9.9, -9999.0, float("nan")):
            result = self.analyzer.update(PiezoChunk(
                channels={"left": np.array([0.0, invalid]),
                          "right": np.zeros(2)}, scan_rate=self.rate,
                start_sample=0), 150)
            self.assertFalse(result.left.valid)
            self.assertFalse(result.right.valid)

    def test_fio3_placeholder_invalidates_window_before_analog_spike_repair(self) -> None:
        count = int(self.settings.window_seconds * self.rate)
        axis = np.arange(count)
        reference = ((axis - 16) % 32 >= 4).astype(float)
        wave = .02 * np.cos(2 * np.pi * 125 * axis / self.rate)

        def push(start, left, right, states, dropped=0):
            return self.analyzer.update(PiezoChunk(
                channels={"left": left, "right": right}, scan_rate=self.rate,
                start_sample=start, reference_state=states, dropped_samples=dropped,
            ), 125.0)

        self.assertIsNone(push(0, wave[:200], wave[:200], reference[:200]))
        bad_reference = reference[200:400].copy()
        bad_reference[15] = 65535
        with_spike = wave[200:400].copy()
        with_spike[15] = 10.118651
        invalid = push(200, with_spike, with_spike, bad_reference, dropped=1)
        self.assertIn("0xFFFF", invalid.status)
        self.assertEqual(invalid.repaired_saturation_samples, 0)
        self.assertIsNone(invalid.left.shaft_vector_v)
        self.assertFalse(invalid.synchronous_fit_valid)
        self.assertIsNone(push(400, wave[:-200], wave[:-200], reference[:-200]))
        result = push(400 + count - 200, wave[-200:], wave[-200:], reference[-200:])
        self.assertTrue(result.shaft_angle_synchronous)

    def test_other_illegal_fio3_states_are_rejected_without_driver_flag(self) -> None:
        for invalid in (-9999.0, np.nan, np.inf, -1.0, 2.0):
            with self.subTest(invalid=invalid):
                result = self.analyzer.update(PiezoChunk(
                    channels={"left": np.zeros(5), "right": np.zeros(5)},
                    reference_state=np.array([1, 0, invalid, 0, 1]),
                    scan_rate=self.rate, start_sample=0,
                ), 150.0)
                self.assertIn("同步 FIO3 参考丢样或无效", result.status)
                self.assertFalse(result.synchronous_fit_valid)

    def test_sync_rpm_uses_accumulated_periods_not_discrete_median(self) -> None:
        rate = 30_030.029296875
        count = round(2 * rate)
        axis = np.arange(count)
        rpm_readings = []
        for hz in (148.30, 148.35):
            with self.subTest(hz=hz):
                reference = np.ones(count)
                edge_samples = np.ceil(0.002 * rate + np.arange(int(2 * hz)) * rate / hz).astype(int)
                for edge in edge_samples:
                    reference[edge:edge + 8] = 0
                wave = .015 * np.cos(2 * np.pi * hz * (axis / rate - .002))
                self.analyzer.reset()
                result = self.analyzer.update(PiezoChunk(
                    channels={"left": wave, "right": wave}, scan_rate=rate,
                    start_sample=0, reference_state=reference,
                ), hz)
                self.assertTrue(result.shaft_angle_synchronous, result.status)
                self.assertAlmostEqual(result.synchronous_reference_hz * 60, hz * 60, delta=.2)
                self.assertEqual(result.rpm, result.synchronous_reference_hz * 60)
                rpm_readings.append(result.rpm)
        self.assertGreater(rpm_readings[1] - rpm_readings[0], 2.8)

    def test_per_cycle_fit_rejects_false_period_and_nonsaturating_impulses(self) -> None:
        rate, hz, first = 30_000, 150, 70
        axis = np.arange(2 * rate)
        period = rate // hz
        edges = np.arange(first, len(axis) - 8, period)
        reference = np.ones(len(axis))
        for edge in edges:
            reference[edge:edge + 8] = 0
        reference[edges[90]:edges[90] + 8] = 1  # Missed turn, not a missing scan.
        start = (first - 0.5) / rate + self.settings.reference_channel_delay_us * 1e-6
        left = .002 * np.cos(2 * np.pi * hz * (axis / rate - start) + np.deg2rad(29))
        right = .003 * np.cos(
            2 * np.pi * hz * (axis / rate + self.settings.interchannel_delay_us * 1e-6 - start)
            + np.deg2rad(114)
        )
        left[edges[40] + 37] += 6.5
        right[edges[240] + 61] -= 5.25
        result = self.analyzer.update(PiezoChunk(
            channels={"left": left, "right": right}, scan_rate=rate,
            start_sample=0, reference_state=reference,
        ), hz)
        self.assertTrue(result.synchronous_fit_valid, result.status)
        self.assertIn("跳过 1 个畸变周期", result.status)
        self.assertAlmostEqual(result.rpm, hz * 60, places=5)
        self.assertEqual(result.repaired_saturation_samples, 0)
        for side, amplitude, angle in ((result.left, .002, 29), (result.right, .003, 114)):
            value = complex(*side.shaft_vector_v)
            self.assertAlmostEqual(abs(value), amplitude, delta=2e-6)
            self.assertAlmostEqual(np.angle(value, deg=True), angle, delta=.1)

    def test_windows_with_too_many_rejected_cycles_have_no_sync_vector(self) -> None:
        rate, hz = 30_000, 150
        axis = np.arange(2 * rate)
        edges = np.arange(70, len(axis) - 8, rate // hz)
        reference = np.ones(len(axis))
        for edge in edges:
            reference[edge:edge + 8] = 0
        right = .03 * np.cos(2 * np.pi * hz * axis / rate)
        left = right.copy()
        left[edges[::4] + 9] += 6
        result = self.analyzer.update(PiezoChunk(
            channels={"left": left, "right": right}, scan_rate=rate,
            start_sample=0, reference_state=reference,
        ), hz)
        self.assertTrue(result.right.valid)  # FFT stays useful for diagnosis.
        self.assertFalse(result.synchronous_fit_valid)
        self.assertIsNone(result.left.shaft_vector_v)
        self.assertIsNone(result.right.shaft_vector_v)
        self.assertIn("干净整圈不足", result.status)

    def test_one_isolated_saturation_spike_is_repaired_without_erasing_window(self) -> None:
        time_axis = np.arange(self.rate * 2) / self.rate
        left = .02 * np.cos(2 * np.pi * 150 * time_axis)
        right = .03 * np.cos(2 * np.pi * 150 * time_axis)
        left[731] = 9.9
        result = self.run_window(left, right)
        self.assertTrue(result.left.valid)
        self.assertTrue(result.right.valid)
        self.assertEqual(result.repaired_saturation_samples, 1)
        self.assertIn("插值修复 1 个孤立饱和尖峰", result.status)

    def test_consecutive_saturation_is_still_rejected(self) -> None:
        time_axis = np.arange(200) / self.rate
        left = .02 * np.cos(2 * np.pi * 150 * time_axis)
        left[70:73] = 9.9
        result = self.analyzer.update(PiezoChunk(
            channels={"left": left, "right": left.copy()},
            scan_rate=self.rate, start_sample=0,
        ), 150.0)
        self.assertFalse(result.left.valid)
        self.assertIn("连续或过多", result.status)

    def test_one_weak_side_does_not_create_relative_phase(self) -> None:
        t = np.arange(self.rate * 2) / self.rate
        left = .02 * np.cos(2 * np.pi * 150 * t)
        result = self.run_window(left, np.zeros_like(left))
        self.assertTrue(result.left.valid)
        self.assertFalse(result.right.valid)
        self.assertIsNone(result.relative_phase_degrees)

    def test_single_accelerometer_ignores_disabled_side_and_keeps_sync_angle(self) -> None:
        profiles = {
            "left": {
                "sensor_type": "accelerometer",
                "model": "test accelerometer",
                "sensitivity_mv_per_g": 100.0,
                "display_unit": "g",
                "polarity": 1,
            },
            "right": {
                "sensor_type": "disabled",
                "model": "",
                "sensitivity_mv_per_g": 0.0,
                "display_unit": "mV",
                "polarity": 1,
            },
        }
        self.analyzer = DualPiezoAnalyzer(self.settings, sensor_profiles=profiles)
        frequency = 125.0
        count = self.rate * 2
        axis = np.arange(count) / self.rate
        left = .1 * np.cos(2 * np.pi * frequency * axis)
        # An unconnected/disabled input may be saturated or noisy; it must not
        # invalidate the installed accelerometer side.
        right = np.full(count, 9.9)
        reference = np.ones(count)
        for edge in range(16, count, int(self.rate / frequency)):
            reference[edge:edge + 4] = 0.0
        result = self.run_window(left, right, pulse_hz=frequency, reference=reference)
        self.assertTrue(result.left.valid)
        self.assertFalse(result.right.valid)
        self.assertTrue(result.shaft_angle_synchronous)
        self.assertIsNotNone(result.left.shaft_phase_degrees)
        self.assertIsNone(result.relative_phase_degrees)
        self.assertIn("单侧同步 1X 有效", result.status)
        profile = sensor_profiles_from_config(profiles)["left"]
        self.assertAlmostEqual(profile.convert_amplitude(result.left.amplitude_v), 1.0, places=3)

    def test_accelerometer_requires_sensitivity_for_physical_units(self) -> None:
        with self.assertRaises(ValueError):
            SensorProfile(
                sensor_type="accelerometer",
                display_unit="g",
                sensitivity_mv_per_g=0.0,
            ).validate()
        with self.assertRaises(ValueError):
            SensorProfile(
                sensor_type="accelerometer",
                display_unit="mV",
                sensitivity_mv_per_g=0.0,
            ).validate()

    def test_mixed_device_channels_do_not_claim_relative_or_shaft_phase(self) -> None:
        frequency = 125.0
        count = self.rate * 2
        axis = np.arange(count) / self.rate
        left = .02 * np.cos(2 * np.pi * frequency * axis)
        right = .03 * np.cos(2 * np.pi * frequency * axis + np.deg2rad(70))
        reference = np.ones(count)
        for edge in range(16, count, int(self.rate / frequency)):
            reference[edge:edge + 4] = 0.0
        result = None
        for start in range(0, count, 200):
            result = self.analyzer.update(PiezoChunk(
                channels={"left": left[start:start + 200],
                          "right": right[start:start + 200]},
                reference_state=reference[start:start + 200],
                scan_rate=self.rate,
                start_sample=start,
                channels_synchronized=False,
                reference_synchronized=False,
                acquisition_backend="ni9234+labjack",
            ), frequency)
        self.assertTrue(result.left.valid)
        self.assertTrue(result.right.valid)
        self.assertIsNone(result.relative_phase_degrees)
        self.assertFalse(result.shaft_angle_synchronous)
        self.assertIn("不同时钟", result.status)
        self.assertIn("不输出转子绝对角", result.status)

    def test_one_bad_optical_snapshot_does_not_reject_stable_window(self) -> None:
        t = np.arange(self.rate * 2) / self.rate
        wave = .02 * np.cos(2 * np.pi * 150 * t)
        optical = np.full(40, 150.0)
        optical[18] = 195.0
        result = self.run_window(wave, wave, optical)
        self.assertTrue(result.left.valid)
        self.assertAlmostEqual(result.rpm, 9000.0)
        self.assertAlmostEqual(result.rpm_variation, 0.0)
        self.assertAlmostEqual(result.reference_min_hz, 150.0)
        self.assertAlmostEqual(result.reference_max_hz, 150.0)
        self.assertGreater(result.reference_held_fraction, 0.0)
        self.assertIn("异常跳变读数已滤波保持", result.status)

    def test_one_out_of_range_snapshot_holds_last_reference_and_reports_range(self) -> None:
        t = np.arange(self.rate * 2) / self.rate
        wave = .02 * np.cos(2 * np.pi * 150 * t)
        optical = np.full(40, 150.0)
        optical[18] = 260.0
        result = self.run_window(wave, wave, optical)
        self.assertTrue(result.left.valid)
        self.assertAlmostEqual(result.reference_min_hz, 150.0)
        self.assertAlmostEqual(result.reference_hz, 150.0)
        self.assertAlmostEqual(result.reference_max_hz, 150.0)
        self.assertGreater(result.reference_held_fraction, 0.0)
        self.assertIn("异常跳变读数已滤波保持", result.status)

    def test_consistent_frequency_step_is_accepted_after_confirmation(self) -> None:
        analyzer = DualPiezoAnalyzer(self.settings)
        self.assertEqual(analyzer._filter_reference_jump(150.0), (150.0, False, False))
        for _ in range(self.settings.reference_change_confirm_updates - 1):
            filtered, held, changed = analyzer._filter_reference_jump(168.0)
            self.assertAlmostEqual(filtered, 150.0)
            self.assertTrue(held)
            self.assertFalse(changed)
        filtered, held, changed = analyzer._filter_reference_jump(168.0)
        self.assertAlmostEqual(filtered, 168.0)
        self.assertFalse(held)
        self.assertTrue(changed)

    def test_sustained_speed_drift_still_rejects_one_x(self) -> None:
        t = np.arange(self.rate * 2) / self.rate
        wave = .02 * np.cos(2 * np.pi * 150 * t)
        optical = np.linspace(150.0, 165.0, 40)
        result = self.run_window(wave, wave, optical)
        self.assertFalse(result.left.valid)
        self.assertTrue(result.left.preview)
        self.assertTrue(result.preview_only)
        self.assertIsNotNone(result.left.tone)
        self.assertGreater(result.left.amplitude_v, 0)
        self.assertGreater(result.rpm_variation, self.settings.rpm_variation_limit)
        self.assertIn("候选峰预览", result.status)
        self.assertIn("非有效 1X", result.status)
        self.assertAlmostEqual(result.reference_min_hz, 150.0)
        self.assertAlmostEqual(result.reference_max_hz, 165.0)

    def test_weak_one_x_remains_visible_as_reference_locked_preview(self) -> None:
        settings = PiezoSettings(
            window_seconds=2,
            interchannel_delay_us=8,
            minimum_snr=1000.0,
        )
        self.analyzer = DualPiezoAnalyzer(settings)
        rng = np.random.default_rng(7)
        time_axis = np.arange(self.rate * 2) / self.rate
        left = 2e-5 * np.cos(2 * np.pi * 150 * time_axis) + rng.normal(
            0.0, 2e-4, len(time_axis)
        )
        right = rng.normal(0.0, 2e-4, len(time_axis))
        result = self.run_window(left, right, pulse_hz=150.0)
        self.assertAlmostEqual(result.frequency_hz, 150.0, places=6)
        self.assertTrue(result.preview_only)
        self.assertTrue(result.left.preview)
        self.assertIsNotNone(result.left.tone)
        self.assertGreater(result.left.amplitude_v, 0.0)
        self.assertIn("按光电转频直接提取", result.status)
        self.assertIn("不用于动平衡标定", result.status)


class PiezoRecordTest(unittest.TestCase):
    def test_record_contains_both_voltages_and_explicit_limitations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            recorder = PiezoRecordService(Path(directory))
            path = recorder.start({"operator": "test", "product_id": "P-001"})
            recorder.append_waveform(PiezoChunk(
                channels={"left": np.array([.01, .02]),
                          "right": np.array([-.03, -.04])},
                reference_state=np.array([1.0, 0.0]),
                scan_rate=1000, start_sample=10), 150)
            recorder.stop()
            metadata = json.loads((path / "measurement_metadata.json").read_text())
            self.assertEqual(metadata["source"], "amplified_piezo_left_right")
            self.assertTrue(metadata["shaft_reference_streamed"])
            self.assertTrue(metadata["shaft_angle_synchronous"])
            self.assertFalse(metadata["shaft_angle_calibrated"])
            with (path / "P-001_piezo_left_right_raw.csv").open(
                encoding="utf-8-sig"
            ) as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[0][2:], [
                "left_voltage_v", "left_piezo_voltage_mv",
                "right_voltage_v", "right_piezo_voltage_mv", "fio3_state"
            ])
            self.assertEqual(rows[1][2:], [
                "0.01", "10.0", "-0.03", "-30.0", "1.0"
            ])

    def test_mixed_sensor_record_exports_voltage_and_engineering_units(self) -> None:
        sensors = {
            "left": {
                "sensor_type": "accelerometer", "model": "PCB 353B15",
                "sensitivity_mv_per_g": 10.0, "display_unit": "g", "polarity": 1,
            },
            "right": {
                "sensor_type": "piezo", "model": "piezo",
                "sensitivity_mv_per_g": 0.0, "display_unit": "mV", "polarity": 1,
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            recorder = PiezoRecordService(Path(directory))
            path = recorder.start({"sensors": sensors, "product_id": "ACC-01"})
            recorder.append_waveform(PiezoChunk(
                channels={"left": np.array([.002]), "right": np.array([-.03])},
                reference_state=np.array([1.0]), scan_rate=25_600,
                acquisition_backend="ni9234+labjack",
                channels_synchronized=False, reference_synchronized=False,
            ), 180.0)
            recorder.stop()
            with (path / "ACC-01_piezo_left_right_raw.csv").open(
                encoding="utf-8-sig"
            ) as handle:
                rows = list(csv.reader(handle))
            self.assertIn("left_acceleration_g", rows[0])
            self.assertIn("left_acceleration_m_s2", rows[0])
            self.assertIn("right_piezo_voltage_mv", rows[0])
            self.assertAlmostEqual(float(rows[1][3]), 0.2)
            self.assertAlmostEqual(float(rows[1][4]), 0.2 * 9.80665)
            metadata = json.loads(
                (path / "measurement_metadata.json").read_text()
            )
            self.assertFalse(metadata["shaft_angle_synchronous"])

    def test_a1001_record_and_current_export_keep_t7_sync_and_volts(self) -> None:
        profile = dict(sensor_type="accelerometer", input_source=LABJACK_IEPE,
                       model="PCB 352B + A1001", sensitivity_mv_per_g=1000, display_unit="g")
        sensors = {"left": profile, "right": profile}
        chunk = PiezoChunk(
            channels={"left": np.array([.125]), "right": np.array([-.25])},
            reference_state=np.array([1.0]), acquisition_backend="labjack+external_iepe",
        )

        def read_raw(path):
            with path.open(encoding="utf-8-sig") as handle:
                return next(csv.DictReader(handle))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recorder = PiezoRecordService(root / "recording")
            recorded = recorder.start({"sensors": sensors, "product_id": "A1001"})
            recorder.append_waveform(chunk, 150.0)
            recorder.stop()
            metadata = json.loads((recorded / "measurement_metadata.json").read_text())
            self.assertEqual(metadata["acquisition_backend"], "labjack+external_iepe")
            self.assertTrue(metadata["shaft_angle_synchronous"])
            self.assertEqual(read_raw(recorded / "A1001_piezo_left_right_raw.csv")["left_acceleration_g"], "0.125")

            paths = ExportService(root / "export").export_piezo(
                chunk, PiezoSpectrumAnalysis(
                    frequencies=np.array([150.0]),
                    amplitudes={"left": np.array([.125]), "right": np.array([.25])},
                    metrics={"left": Metrics(), "right": Metrics()}, frequency_resolution=.5,
                ), sensors=sensors,
            )
            metadata = json.loads((paths["raw"].parent / "measurement_metadata.json").read_text())
            self.assertEqual(metadata["channels"]["left"], "AIN0")
            self.assertEqual(metadata["channels"]["right"], "AIN3")
            self.assertTrue(metadata["reference_synchronized"])
            raw = read_raw(paths["raw"])
            self.assertEqual(raw["right_voltage_v"], "-0.25")
            self.assertEqual(raw["right_acceleration_g"], "-0.25")

    def test_fixed_duration_record_trims_last_chunk_and_writes_dictionary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            recorder = PiezoRecordService(Path(directory))
            path = recorder.start({
                "product_id": "转子 A 01",
                "record_duration_seconds": 2.0,
            })
            first = PiezoChunk(
                channels={"left": np.arange(12) / 100.0,
                          "right": -np.arange(12) / 100.0},
                reference_state=np.zeros(12), scan_rate=10, start_sample=100,
            )
            second = PiezoChunk(
                channels={"left": np.arange(12, 24) / 100.0,
                          "right": -np.arange(12, 24) / 100.0},
                reference_state=np.ones(12), scan_rate=10, start_sample=112,
            )
            self.assertFalse(recorder.append_waveform(
                first, 5.0, summary={"rpm": 300.0, "speed_quality": "稳定"}
            ))
            self.assertTrue(recorder.append_waveform(
                second, 5.0, summary={"rpm": 301.0, "speed_quality": "稳定"}
            ))
            recorder.stop()
            raw_path = path / "转子_A_01_piezo_left_right_raw.csv"
            with raw_path.open(encoding="utf-8-sig") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(len(rows), 21)
            self.assertEqual(rows[1][0:2], ["100", "0.0"])
            self.assertEqual(rows[-1][0:2], ["119", "1.9"])
            metadata = json.loads(
                (path / "measurement_metadata.json").read_text(encoding="utf-8")
            )
            self.assertTrue(metadata["capture_complete"])
            self.assertEqual(metadata["target_sample_count"], 20)
            self.assertEqual(metadata["recorded_sample_count"], 20)
            self.assertEqual(metadata["actual_duration_seconds"], 2.0)
            dictionary_path = path / "转子_A_01_field_dictionary.csv"
            with dictionary_path.open(encoding="utf-8-sig") as handle:
                dictionary_rows = list(csv.DictReader(handle))
            fields = {(row["data_file"], row["field"]) for row in dictionary_rows}
            self.assertIn((raw_path.name, "left_voltage_v"), fields)
            self.assertIn(("转子_A_01_rotor_photoelectric_snapshots.csv",
                           "fio3_corrected_frequency_hz"), fields)
            self.assertIn(("转子_A_01_piezo_one_x.jsonl", "left.amplitude_v"), fields)
            summary_path = path / "转子_A_01_measurement_summary.csv"
            with summary_path.open(encoding="utf-8-sig") as handle:
                summary_rows = list(csv.DictReader(handle))
            self.assertEqual(len(summary_rows), 2)
            self.assertEqual(summary_rows[0]["time_s"], "1.1")
            self.assertEqual(summary_rows[-1]["time_s"], "1.9")
            self.assertEqual(summary_rows[-1]["sample_index"], "119")
            self.assertEqual(summary_rows[-1]["rpm"], "301.0")
            self.assertIn((summary_path.name, "left_one_x_rms_value"), fields)

    def test_current_export_includes_mixed_sensor_engineering_units(self) -> None:
        sensors = {
            "left": {
                "sensor_type": "accelerometer", "model": "PCB 353B15",
                "sensitivity_mv_per_g": 10.0, "display_unit": "g", "polarity": 1,
            },
            "right": {
                "sensor_type": "piezo", "model": "piezo",
                "sensitivity_mv_per_g": 0.0, "display_unit": "mV", "polarity": 1,
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            chunk = PiezoChunk(
                channels={"left": np.array([.002]), "right": np.array([-.03])},
                reference_state=np.array([1.0]), scan_rate=25_600,
                acquisition_backend="ni9234+labjack",
                channels_synchronized=False, reference_synchronized=False,
            )
            analysis = PiezoSpectrumAnalysis(
                frequencies=np.array([180.0]),
                amplitudes={"left": np.array([.00024]),
                            "right": np.array([.058])},
                metrics={"left": Metrics(), "right": Metrics()},
                frequency_resolution=0.390625,
            )
            paths = ExportService(Path(directory)).export_piezo(
                chunk, analysis, product_id="P-EXPORT", sensors=sensors,
                summary={
                    "rpm": 10_800.0,
                    "left_smoothed_ac_rms_value": 0.25,
                    "left_smoothed_ac_rms_unit": "g",
                    "one_x_frequency_hz": 180.0,
                },
                device={
                    "channels": {"piezo_left": "AIN0", "piezo_right": "AIN3",
                                 "piezo_reference": "DIO3"},
                    "ni9234": {"module": "cDAQ1Mod1", "left_channel": "ai0"},
                },
            )
            with paths["spectrum"].open(encoding="utf-8-sig") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[0], [
                "frequency_hz", "left_amplitude_v", "left_amplitude_g",
                "left_amplitude_m_s2", "right_amplitude_v",
                "right_amplitude_mv",
            ])
            self.assertAlmostEqual(float(rows[1][2]), 0.024)
            self.assertAlmostEqual(float(rows[1][5]), 58.0)
            self.assertEqual(paths["raw"].name, "P-EXPORT_piezo_left_right_raw.csv")
            self.assertEqual(paths["spectrum"].name, "P-EXPORT_piezo_left_right_fft.csv")
            self.assertEqual(paths["summary"].name, "P-EXPORT_measurement_summary.csv")
            self.assertTrue(paths["field_dictionary"].exists())
            with paths["summary"].open(encoding="utf-8-sig") as handle:
                summary_rows = list(csv.DictReader(handle))
            self.assertEqual(summary_rows[0]["rpm"], "10800.0")
            self.assertEqual(summary_rows[0]["one_x_frequency_hz"], "180.0")
            metadata = json.loads(
                (paths["raw"].parent / "measurement_metadata.json").read_text()
            )
            self.assertEqual(metadata["source"], "ni9234+labjack")
            self.assertFalse(metadata["reference_synchronized"])


if __name__ == "__main__":
    unittest.main()
