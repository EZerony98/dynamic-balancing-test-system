"""Hardware-free tests for selectable NI/LabJack acquisition contracts."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from drivers.vibration_source import (
    VibrationAcquisitionSource,
    _resample,
    _select_ni9234_module,
)
from models.data import AcquisitionChunk, PiezoChunk
from models.sensors import LABJACK_IEPE


class _FakeNiTask:
    def read(self, number_of_samples_per_channel, timeout):
        return np.ones(number_of_samples_per_channel, dtype=float)


class _FakeDualNiTask:
    def read(self, number_of_samples_per_channel, timeout):
        return [
            np.ones(number_of_samples_per_channel, dtype=float),
            np.full(number_of_samples_per_channel, 2.0, dtype=float),
        ]


class _FakeLabJack:
    def __init__(self):
        self.config = {}
        self.scan_rate = 4000.0

    def open(self, mode):
        return {"mode": mode, "serial": "T7-FIXTURE"}

    def read(self):
        return AcquisitionChunk(
            piezo=PiezoChunk(
                channels={
                    "left": np.zeros(4),
                    "right": np.array([.1, .2, .3, .4]),
                },
                reference_state=np.array([1.0, 1.0, 0.0, 0.0]),
                scan_rate=4_000.0,
            ),
            hardware_frequencies={"motor_hall": 125.0},
        )


class VibrationSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parents[1] / "config" / "devices.json"
        cls.device = json.loads(path.read_text(encoding="utf-8"))["acquisition_device"]

    def test_resample_keeps_endpoints_and_requested_count(self):
        result = _resample(np.array([0.0, 1.0, 2.0]), 5)
        self.assertEqual(len(result), 5)
        self.assertAlmostEqual(result[0], 0.0)
        self.assertAlmostEqual(result[-1], 2.0)

    def test_configured_ni_module_is_used_when_present(self):
        inventory = [("MyChassisMod2", "NI 9234"), ("Dev1", "USB-6001")]
        self.assertEqual(
            _select_ni9234_module("MyChassisMod2", inventory),
            "MyChassisMod2",
        )

    def test_sole_ni9234_is_auto_selected_when_default_alias_is_wrong(self):
        inventory = [("BalanceRigMod1", "NI 9234"), ("BalanceRig", "cDAQ-9174")]
        self.assertEqual(
            _select_ni9234_module("cDAQ1Mod1", inventory),
            "BalanceRigMod1",
        )

    def test_missing_ni9234_reports_discovered_inventory(self):
        with self.assertRaisesRegex(RuntimeError, "USB6001"):
            _select_ni9234_module(
                "cDAQ1Mod1", [("USB6001", "USB-6001")]
            )

    def test_a1001_uses_only_t7_and_preserves_sensor_and_reference_samples(self):
        profile = dict(sensor_type="accelerometer", input_source=LABJACK_IEPE,
                       model="PCB 352B + A1001", sensitivity_mv_per_g=1000, display_unit="g")
        source = VibrationAcquisitionSource(self.device, {"left": profile, "right": profile})
        source.labjack = _FakeLabJack()
        source.labjack.config["piezo_scan_rate"] = 25600  # previous NI session
        with patch.object(source, "_open_ni") as ni_open:
            info = source.open("piezo")
        ni_open.assert_not_called()
        self.assertIn("外置 IEPE", info["name"])
        self.assertEqual(self.device["piezo_scan_rate"], source.labjack.config["piezo_scan_rate"])
        chunk = source.read().piezo
        self.assertEqual(chunk.acquisition_backend, "labjack+external_iepe")
        self.assertTrue(chunk.reference_synchronized)
        self.assertTrue(chunk.channels_synchronized)
        np.testing.assert_array_equal(chunk.channels["right"], [.1, .2, .3, .4])
        np.testing.assert_array_equal(chunk.reference_state, [1, 1, 0, 0])
        self.assertEqual(source.sensor_profiles["right"].convert_amplitude(.4), .4)

    def test_one_iepe_side_uses_ni_values_and_disables_cross_device_phase(self):
        profiles = {
            "left": {
                "sensor_type": "accelerometer",
                "model": "PCB 353B15",
                "sensitivity_mv_per_g": 10.0,
                "display_unit": "g",
                "polarity": 1,
            },
            "right": {
                "sensor_type": "piezo",
                "model": "piezo",
                "sensitivity_mv_per_g": 0.0,
                "display_unit": "mV",
                "polarity": 1,
            },
        }
        source = VibrationAcquisitionSource(self.device, profiles)
        source.labjack = _FakeLabJack()
        source.task = _FakeNiTask()
        self.assertEqual(source._ni_input_sides(), ["left"])
        source._ni_sides = ["left"]
        source.scans_per_read = 4
        source.scan_rate = 4_000.0
        chunk = source.read().piezo
        np.testing.assert_allclose(chunk.channels["left"], .01)
        np.testing.assert_allclose(chunk.channels["right"], [.1, .2, .3, .4])
        self.assertFalse(chunk.channels_synchronized)
        self.assertFalse(chunk.reference_synchronized)
        self.assertEqual(chunk.acquisition_backend, "ni9234+labjack")

    def test_two_iepe_sides_share_ni_clock_and_keep_relative_phase_eligible(self):
        profiles = {
            "left": {
                "sensor_type": "accelerometer", "model": "left",
                "sensitivity_mv_per_g": 10.0, "display_unit": "g", "polarity": 1,
            },
            "right": {
                "sensor_type": "accelerometer", "model": "right",
                "sensitivity_mv_per_g": 20.0, "display_unit": "g", "polarity": 1,
            },
        }
        source = VibrationAcquisitionSource(self.device, profiles)
        source.labjack = _FakeLabJack()
        source.task = _FakeDualNiTask()
        source._ni_sides = ["left", "right"]
        source.scans_per_read = 4
        source.scan_rate = 4_000.0
        chunk = source.read().piezo
        np.testing.assert_allclose(chunk.channels["left"], .01)
        np.testing.assert_allclose(chunk.channels["right"], .04)
        self.assertTrue(chunk.channels_synchronized)
        self.assertFalse(chunk.reference_synchronized)


if __name__ == "__main__":
    unittest.main()

