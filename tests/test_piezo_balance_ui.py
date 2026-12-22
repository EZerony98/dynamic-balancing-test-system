"""Headless UI/worker integration for the active dual-piezo mode."""

import unittest
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QDoubleSpinBox, QGroupBox, QMessageBox

from main import CONFIG
from models.data import AcquisitionChunk, PiezoChunk, TargetToneAnalysis
from models.dual_plane_balance import DualPlaneCorrection, InfluenceCalibration, PlaneCorrection
from models.piezo_balance import Piezo1XResult, PiezoSettings, PiezoSideResult
from models.sensors import LABJACK_IEPE
from repositories.removal_result import RemovalResultStore
from services.config_service import ConfigService
from ui.main_window import MainWindow
from ui.pages.production_pages import DualPlaneBalancePage, TrialCalibrationPage
from utils.paths import PROJECT_DIR
from workers.acquisition_worker import AcquisitionWorker


class PiezoBalanceUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _angle_swing_page():
        page = DualPlaneBalancePage()
        page.set_product_model(InfluenceCalibration(
            ((1 + 0j, 0j), (0j, 1 + 0j)), 9000, (.01, .01), (3.5, 3.5), "cw", 1.0, {},
        ))
        return page

    @staticmethod
    def _angle_swing_result(left, right, *, weak=False):
        def plane(remove_cw):
            if remove_cw is None:
                return PlaneCorrection(0.0, 0.0, None)
            addition = (remove_cw - 180.0) % 360.0
            return PlaneCorrection(
                .001, .286, None if weak else addition, display_angle_along_rotation=addition,
            )

        return DualPlaneCorrection(9000, plane(left), plane(right), "弱信号" if weak else "")

    def test_correction_sector_crosses_zero_and_follows_readout_and_correction_mode(self):
        page = self._angle_swing_page()
        self.addCleanup(page.close)
        page.set_correction_result(self._angle_swing_result(350, 20))
        self.assertIsNone(page.left_polar.angle_swing)
        latest = self._angle_swing_result(14, 55, weak=True)
        page.set_correction_result(latest)

        left = page.left_polar.angle_swing
        right = page.right_polar.angle_swing
        self.assertEqual((left.start_degrees, left.span_degrees), (350, 24))
        self.assertEqual((right.start_degrees, right.span_degrees), (20, 35))
        self.assertEqual(page.left_polar.angle, 14)
        self.assertTrue(left.includes_estimates)
        self.assertIn("350.0° → 14.0°", left.caption)
        self.assertIn("含估算", left.caption)

        page.direction.setCurrentIndex(page.direction.findData("ccw"))
        left = page.left_polar.angle_swing
        self.assertEqual((left.start_degrees, left.span_degrees), (346, 24))
        self.assertEqual(page.left_polar.angle, 346)
        page.correction.setCurrentIndex(page.correction.findData(False))
        left = page.left_polar.angle_swing
        self.assertEqual((left.start_degrees, left.span_degrees), (166, 24))
        self.assertEqual(page.left_polar.angle, 166)
        page.set_correction_result(latest, held=True)
        self.assertEqual(page.left_polar.angle_swing, left)
        self.assertEqual(left.window_count, 2)

    def test_correction_sector_keeps_only_recent_windows_and_resets_on_invalid_result(self):
        page = self._angle_swing_page()
        self.addCleanup(page.close)
        page.set_correction_result(self._angle_swing_result(200, 42))
        for angle in range(350, 356):
            page.set_correction_result(self._angle_swing_result(angle, None))
        left = page.left_polar.angle_swing
        self.assertEqual((left.start_degrees, left.span_degrees, left.window_count), (350, 5, 6))
        self.assertFalse(left.includes_estimates)
        self.assertIsNone(page.right_polar.angle_swing)

        page.set_correction_result(None, "采集异常")
        self.assertIsNone(page.left_polar.angle_swing)
        current = self._angle_swing_result(25, 42)
        page.set_correction_result(current)
        self.assertIsNone(page.left_polar.angle_swing)
        page.set_correction_result(current)
        self.assertEqual(page.left_polar.angle_swing.span_degrees, 0.0)
        page.clear_measurement()
        self.assertIsNone(page.left_polar.angle_swing)

    def test_speed_limits_are_independent_and_saved_without_touching_one_x(self):
        config = CONFIG.load_all()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "config"
            folder.mkdir()
            original = config["process"]["piezo_balance"]
            original = dict(original)
            (folder / "process.json").write_text(json.dumps(config["process"]), encoding="utf-8")
            window = MainWindow(config, root)
            try:
                page = window.settings_page
                fields = page.balance_limit_fields
                self.assertEqual(fields["production_speed_tolerance"].value(), 5.0)
                self.assertEqual(fields["trial_speed_tolerance"].value(), 2.0)
                fields["production_speed_tolerance"].setValue(15.0)
                fields["trial_speed_tolerance"].setValue(3.5)
                page.save_balance_limits.click()
                saved = ConfigService(folder).load("process")
                self.assertEqual(saved["dual_plane_limits"], {
                    "production_speed_tolerance": .15, "trial_speed_tolerance": .035,
                })
                self.assertEqual(saved["piezo_balance"], original)
                self.assertEqual(window.dual_plane_page.speed_tolerance, .15)
                self.assertEqual(window.calibration_page.speed_tolerance, .035)
                self.assertIn("±3.5%", window.calibration_page.speed_limit_note.text())
                self.assertIn("已保存", page.balance_limits_status.text())
            finally:
                window.close()
                self.app.processEvents()

    def test_two_traces_and_synchronized_response_angles_without_fake_unbalance(self):
        config = CONFIG.load_all()
        config["process"]["sensors"] = {}
        config["process"]["piezo_balance"]["ppr"] = 1
        window = MainWindow(config, PROJECT_DIR)
        try:
            self.assertNotIn("激光", window.windowTitle())
            self.assertIn("左右压电", window.ui.laserSectionLabel.text())
            self.assertEqual(window.ui.navigationList.item(0).text(), "双面动平衡")
            self.assertEqual(window.ui.navigationList.item(1).text(), "频谱诊断")
            self.assertEqual(window.ui.navigationList.item(3).text(), "去重定位")
            self.assertIs(
                window.ui.contentStack.currentWidget(), window.dual_plane_page
            )
            self.assertIs(
                window.ui.productIdEdit.parent(),
                window.dual_plane_page.production_panel,
            )
            self.assertEqual(window.ui.productIdLabel.text(), "产品 SN")
            self.assertEqual(window.ui.measurementTemplateLabel.text(), "产品型号")
            self.assertEqual(window.motor_hall_ppr_spin_box.value(), 1)
            rate = 4000
            axis = np.arange(2 * rate) / rate
            frequency = 125.0
            left = .02 * np.cos(2 * np.pi * frequency * axis)
            right = .03 * np.cos(2 * np.pi * frequency * axis + np.deg2rad(60))
            reference = np.ones(len(axis))
            for edge in range(16, len(axis), int(rate / frequency)):
                reference[edge:edge + 4] = 0.0
            blocks = iter(range(0, len(left), 200))

            def read():
                start = next(blocks)
                return AcquisitionChunk(
                    piezo=PiezoChunk(channels={
                        "left": left[start:start + 200],
                        "right": right[start:start + 200]},
                        reference_state=reference[start:start + 200],
                        scan_rate=rate, start_sample=start),
                    hardware_frequencies={"motor_hall": frequency},
                )

            worker = AcquisitionWorker(SimpleNamespace(read=read), 1024,
                                       piezo_settings=asdict(window.balance_panel.settings))
            worker.running = True
            worker.data_ready.connect(window._update_acquisition)
            worker.piezo_one_x_ready.connect(window._update_piezo_one_x)
            worker.piezo_analysis_ready.connect(window._update_laser_spectrum)
            errors = []
            worker.error.connect(errors.append)
            for _ in range(40):
                worker._read()
            self.assertFalse(errors)
            self.assertEqual(window.motor_hall_speed_card.value_label.text(), "7500")
            self.assertAlmostEqual(float(window.force_a_card.value_label.text()), 14.14, delta=0.1)
            self.assertAlmostEqual(float(window.force_b_card.value_label.text()), 21.21, delta=0.1)
            self.assertIn("原始电压", window.force_a_card.detail_label.text())
            self.assertIn("20.000 mV", window.balance_panel.left_label.text())
            self.assertIn("30.000 mV", window.balance_panel.right_label.text())
            self.assertIn("相位", window.balance_panel.relative_phase_label.text())
            self.assertNotIn("--", window.balance_panel.left_angle_label.text())
            self.assertNotIn("--", window.balance_panel.right_angle_label.text())
            self.assertNotEqual(window.dual_plane_page.left_angle_value.text(), "--°")
            self.assertNotEqual(window.dual_plane_page.right_angle_value.text(), "--°")
            self.assertEqual(window.dual_plane_page.left_mass_value.text(), "-- mg")
            self.assertEqual(window.dual_plane_page.right_mass_value.text(), "-- mg")
            self.assertNotIn("g·mm", window.balance_panel.left_label.text())
            self.assertGreater(len(window.laser_wave.curve.xData), 0)
            self.assertGreater(len(window.right_wave.curve.xData), 0)
            self.assertGreater(len(window.laser_fft.curve.xData), 0)
            self.assertGreater(len(window.right_fft.curve.xData), 0)
            self.assertGreater(len(window.target_tone_plot.curve.xData), 0)
            self.assertGreater(len(window.right_tone_plot.curve.xData), 0)
            self.assertIsNone(window.laser_wave.second_curve)
            self.assertIsNone(window.right_wave.second_curve)
            self.assertIs(window.ui.laserPlotsLayout.itemAtPosition(0, 0).widget(), window.laser_wave)
            self.assertIs(window.ui.laserPlotsLayout.itemAtPosition(1, 0).widget(), window.right_wave)
            self.assertIs(
                window.ui.laserPlotsLayout.itemAtPosition(0, 2).widget(),
                window.target_tone_plot,
            )
            self.assertIs(
                window.ui.laserPlotsLayout.itemAtPosition(1, 2).widget(),
                window.right_tone_plot,
            )
            self.assertFalse(window.target_tone_plot.isHidden())
            self.assertFalse(window.right_tone_plot.isHidden())
            summary = window._measurement_summary(window.latest_piezo)
            self.assertAlmostEqual(summary["rpm"], 7500.0, places=5)
            self.assertAlmostEqual(
                summary["left_smoothed_ac_rms_value"], 14.142, delta=0.1
            )
            self.assertAlmostEqual(summary["one_x_frequency_hz"], 125.0, delta=0.1)
            self.assertAlmostEqual(summary["left_one_x_peak_value"], 20.0, delta=0.1)
            self.assertAlmostEqual(summary["right_one_x_peak_value"], 30.0, delta=0.1)
            self.assertAlmostEqual(
                summary["left_one_x_rms_value"], 20.0 / np.sqrt(2), delta=0.1
            )
            self.assertTrue(summary["one_x_valid"])
            worker.running = False
        finally:
            window.close()
            self.app.processEvents()

    def test_bad_optical_quality_keeps_preview_plot_but_not_valid_values(self):
        config = CONFIG.load_all()
        config["process"]["sensors"] = {}
        window = MainWindow(config, PROJECT_DIR)
        try:
            axis = np.linspace(0, .05, 200)
            tone = TargetToneAnalysis(
                frequency=150.0, amplitude=.02, rms=.02 / np.sqrt(2),
                phase_degrees=10.0, time_seconds=axis,
                waveform=.02 * np.cos(2 * np.pi * 150 * axis),
            )
            preview = Piezo1XResult(
                frequency_hz=150.0, reference_hz=151.0, rpm=9060,
                rpm_variation=.03, reference_min_hz=147.0,
                reference_max_hz=155.0, preview_only=True,
                left=PiezoSideResult(
                    preview=True, amplitude_v=.02, snr=12, tone=tone),
                right=PiezoSideResult(
                    preview=True, amplitude_v=.03, snr=10, tone=tone),
                status="候选峰预览（非有效 1X）",
            )
            window._update_piezo_one_x(preview)
            self.assertGreater(len(window.target_tone_plot.curve.xData), 0)
            self.assertGreater(len(window.right_tone_plot.curve.xData), 0)
            self.assertIn("候选峰预览", window.target_tone_plot.title_label.text())
            self.assertIn("峰值", window.target_tone_plot.metrics_label.text())
            self.assertIn(
                "最低/中位/最高",
                window.target_tone_plot.metrics_label.toolTip(),
            )
            self.assertIn(
                "最低/中位/最高", window.balance_panel.status_label.text(),
            )
            self.assertIn("20.000 mV（预览）", window.balance_panel.left_label.text())
            self.assertIn("30.000 mV（预览）", window.balance_panel.right_label.text())
        finally:
            window.close()
            self.app.processEvents()

    def test_diagnostic_tone_layout_keeps_text_and_waveforms_visible(self):
        config = CONFIG.load_all()
        config["process"]["piezo_balance"]["analysis_mode"] = "search"
        window = MainWindow(config, PROJECT_DIR)
        try:
            window.resize(1440, 800)
            window.ui.navigationList.setCurrentRow(1)
            window.show()
            scroll = window.ui.spectrumPage
            self.assertIs(window.ui.contentStack.currentWidget(), scroll)
            frequency = 222.185
            time_axis = np.linspace(0, .05, 500)

            def side(amplitude, phase):
                return PiezoSideResult(
                    valid=True, amplitude_v=amplitude, shaft_phase_degrees=phase,
                    tone=TargetToneAnalysis(
                        frequency, amplitude, amplitude / np.sqrt(2), phase,
                        time_axis, amplitude * np.cos(2 * np.pi * frequency * time_axis),
                    ),
                )

            window._update_piezo_one_x(Piezo1XResult(
                frequency_hz=frequency, reference_hz=222.445,
                reference_min_hz=220.809, reference_max_hz=222.445, rpm=13347,
                shaft_angle_synchronous=True, relative_phase_degrees=51.5,
                left=side(.1517732, 255.8), right=side(.2022997, 307.3),
                status="双路同步 1X 有效；机械配重角仍需试重标定",
            ))
            self.assertIn("A 同步角 255.8°", window.balance_panel.left_angle_label.text())
            self.assertIn("最低/中位/最高", window.balance_panel.status_label.text())

            for width in (1440, 1280):
                with self.subTest(width=width):
                    window.resize(width, 800)
                    self.app.processEvents()
                    for panel in (window.target_tone_plot, window.right_tone_plot):
                        for label in (panel.title_label, panel.metrics_label):
                            self.assertGreaterEqual(
                                label.height(), label.heightForWidth(label.width()),
                            )
                        self.assertTrue(panel.rect().contains(panel.plot.geometry()))
                        self.assertGreater(panel.plot.getViewBox().height(), 35)
                        scroll.ensureWidgetVisible(panel, 0, 0)
                        viewport = scroll.viewport()
                        area = QRect(panel.mapTo(viewport, panel.rect().topLeft()), panel.size())
                        self.assertTrue(viewport.rect().contains(area))
        finally:
            window.close()
            self.app.processEvents()

    def test_measurement_settings_hot_apply_while_acquiring(self):
        worker = AcquisitionWorker(SimpleNamespace(), 1024)
        worker.running = True
        errors = []
        worker.error.connect(errors.append)
        values = asdict(worker.piezo_settings)
        values["synchronous_period_variation_limit"] = 0.08
        values["minimum_snr"] = 7.0
        values["correction_minimum_snr"] = 2.7
        worker.set_piezo_settings(values)
        self.assertFalse(errors)
        self.assertAlmostEqual(
            worker.piezo_analyzer.settings.synchronous_period_variation_limit,
            0.08,
        )
        self.assertAlmostEqual(worker.piezo_analyzer.settings.minimum_snr, 7.0)
        self.assertAlmostEqual(worker.piezo_analyzer.settings.effective_correction_minimum_snr, 2.7)

    def test_one_x_settings_have_two_columns_and_persist_the_independent_threshold(self):
        config = CONFIG.load_all()
        settings = config["process"]["piezo_balance"]
        settings["minimum_snr"] = 1.5
        settings.pop("correction_minimum_snr", None)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_folder = root / "config"
            config_folder.mkdir()
            (config_folder / "process.json").write_text(json.dumps(config["process"]), encoding="utf-8")
            window = MainWindow(config, root)
            try:
                def check_dialog(dialog):
                    dialog.resize(900, 580)
                    dialog.show()
                    self.app.processEvents()
                    search = dialog.findChild(QGroupBox, "oneXSearchSettings")
                    sync = dialog.findChild(QGroupBox, "oneXSynchronousSettings")
                    self.assertLess(search.geometry().right(), sync.geometry().left())
                    self.assertEqual(search.geometry().top(), sync.geometry().top())
                    self.assertTrue(dialog.rect().contains(sync.geometry()))
                    spectrum = search.findChild(QDoubleSpinBox, "minimum_snr")
                    correction = search.findChild(QDoubleSpinBox, "correction_minimum_snr")
                    self.assertEqual(spectrum.value(), 1.5)
                    self.assertEqual(correction.value(), 3.0)
                    correction.lineEdit().setText("2" + correction.locale().decimalPoint() + "65")
                    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save).click()
                    return dialog.result()

                with patch.object(QDialog, "exec", check_dialog):
                    window.balance_panel.edit_settings()
                reloaded = PiezoSettings.from_dict(ConfigService(config_folder).load("process")["piezo_balance"])
                self.assertEqual(reloaded.minimum_snr, 1.5)
                self.assertEqual(reloaded.effective_correction_minimum_snr, 2.65)
                self.assertEqual(window.balance_panel.settings, reloaded)
            finally:
                window.close()
                self.app.processEvents()

    def test_left_accelerometer_and_uninstalled_right_are_presented_independently(self):
        config = CONFIG.load_all()
        config["process"]["sensors"] = {
            "left": {
                "sensor_type": "accelerometer",
                "model": "ACC-TEST",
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
        window = MainWindow(config, PROJECT_DIR)
        try:
            self.assertEqual(
                window.settings_page.sensor_controls["left"]["type"].currentData(),
                "accelerometer",
            )
            self.assertEqual(
                window.settings_page.sensor_controls["right"]["type"].currentData(),
                "disabled",
            )
            self.assertIn("左侧加速度传感器", window.ui.laserSectionLabel.text())
            self.assertEqual(window.force_a_card.unit_label.text(), "g")
            self.assertIn("未安装", window.force_b_card.detail_label.text())
            result = Piezo1XResult(
                frequency_hz=150.0,
                left=PiezoSideResult(valid=True, amplitude_v=0.1),
                right=PiezoSideResult(reason="本侧传感器未安装"),
            )
            window.balance_panel.update_result(result)
            self.assertEqual(window.balance_panel.left_label.text(), "左 1.000 g")
            self.assertEqual(window.balance_panel.right_label.text(), "右 -- mV")
        finally:
            window.close()
            self.app.processEvents()

    def test_trial_advisory_requires_confirmation_but_can_publish_model(self):
        with TemporaryDirectory() as temporary:
            page = TrialCalibrationPage(Path(temporary))
            try:
                page.name.setText("ADVISORY-FIXTURE")
                page.rotation.setCurrentIndex(page.rotation.findData("cw"))
                baseline = np.array([.2 + .05j, .05 - .01j])
                responses = (
                    baseline, baseline + [.018 + .006j, .0002], baseline + [.005, .045j],
                )
                for (stage, _), response in zip(page.STAGES, responses):
                    page.records[stage] = {
                        "run_id": stage,
                        "setup": {"serial": "FIXTURE"},
                        "rpm": 8800,
                        "trial_mass_g": .003,
                        "trial_radius_mm": 3.5,
                        "synchronous_vector_v": np.column_stack((response.real, response.imag)).tolist(),
                        "noise_v": [.0001, .0001],
                    }
                self.assertFalse(page.speed_normalization.isChecked())
                page._refresh_trial_warning()
                self.assertIn("左面试重", page.trial_quality_warning.text())
                saved = page.models_dir / "ADVISORY-FIXTURE.json"
                with patch("ui.pages.production_pages.QMessageBox.question", return_value=QMessageBox.No):
                    page.save_model()
                self.assertFalse(saved.exists())
                page.speed_normalization.setChecked(True)
                with patch("ui.pages.production_pages.QMessageBox.question", return_value=QMessageBox.Yes), \
                     patch("ui.pages.production_pages.QMessageBox.information"):
                    page.save_model()
                metadata = json.loads(saved.read_text(encoding="utf-8"))["calibration"]
                self.assertTrue(metadata["speed_normalized"])
                self.assertTrue(metadata["trial_warnings"])
            finally:
                page.close()

    def test_trial_to_model_to_production_correction(self):
        self._check_trial_to_model_to_production_correction({})

    def test_a1001_trial_to_model_to_production_correction(self):
        sensor = dict(sensor_type="accelerometer", input_source=LABJACK_IEPE,
                      model="PCB 352B + A1001", sensitivity_mv_per_g=1000, display_unit="g")
        self._check_trial_to_model_to_production_correction({"left": sensor, "right": sensor})

    def test_a1001_preset_can_be_saved_and_uses_nominal_accelerometer_sensitivity(self):
        config = CONFIG.load_all()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "config"
            folder.mkdir()
            (folder / "process.json").write_text(json.dumps(config["process"]), encoding="utf-8")
            window = MainWindow(config, root)
            try:
                page = window.settings_page
                page._select_352b_both()
                page.sensor_controls["left"]["sensitivity"].setValue(984)
                page._save_sensor_settings()
                saved = ConfigService(folder).load("process")["sensors"]
                self.assertEqual(saved["left"]["input_source"], LABJACK_IEPE)
                self.assertEqual(saved["left"]["sensitivity_mv_per_g"], 984)
                self.assertEqual(saved["right"]["sensitivity_mv_per_g"], 1000)
                self.assertIn("外置 IEPE", window.ui.laserSectionLabel.text())
                self.assertEqual(window.force_b_card.unit_label.text(), "g")
                page.set_sensor_profiles(window.sensor_profiles)
                self.assertEqual(page.sensor_controls["left"]["sensitivity"].value(), 984)
            finally:
                window.close()
                self.app.processEvents()

    def _check_trial_to_model_to_production_correction(self, sensors):
        config = CONFIG.load_all()
        config["process"]["sensors"] = sensors
        config["process"]["piezo_balance"]["analysis_mode"] = "search"
        config["process"]["piezo_balance"]["ppr"] = 1
        window = MainWindow(config, PROJECT_DIR)
        try:
            with TemporaryDirectory() as temporary:
                # Keep the hardware worker disconnected from these UI fixture signals.
                window.start_requested.disconnect(window.worker.start)
                window.stop_requested.disconnect(window.worker.stop)
                window.removal_store = RemovalResultStore(Path(temporary) / "latest-removal.json")
                window.indexing_page.set_saved_job_available(False)
                page = window.calibration_page
                page.data_dir = Path(temporary)
                page.name.setText("MODEL-TRIAL-01")
                page.rotation.setCurrentIndex(page.rotation.findData("cw"))
                rate = config["devices"]["acquisition_device"]["piezo_scan_rate"]
                matrix = np.array([[.02+.009j, .005-.007j], [-.006+.003j, .019-.01j]])
                baseline = np.array([.035+.013j, .027-.009j])

                def sample(values, reference_hz=150.0, synchronous=True, weak=False):
                    def side(value, select_weak=False):
                        return PiezoSideResult(
                            valid=not select_weak, amplitude_v=abs(value), snr=0.0 if select_weak else 100.0,
                            shaft_phase_degrees=float(np.angle(value, deg=True) % 360),
                            shaft_vector_v=(float(value.real), float(value.imag)),
                            noise_floor_v=.001 if select_weak or value == 0 else None,
                        )
                    return Piezo1XResult(
                        frequency_hz=reference_hz, reference_hz=reference_hz,
                        rpm=reference_hz*60, shaft_angle_synchronous=synchronous,
                        synchronous_reference_hz=reference_hz, reference_edge_count=300,
                        relative_phase_degrees=20,
                        synchronous_fit_valid=synchronous,
                        left=side(values[0], weak), right=side(values[1]),
                    )

                def stream_started():
                    self.assertTrue(window._stream_starting)
                    window._device_connected({"serial": "T7-FIXTURE"})
                    window._stream_started(rate, "piezo")

                def end_stream():
                    window.stop_acquisition()
                    window._stream_stopped()

                for index, values in enumerate((
                    baseline, baseline + matrix[:, 0], baseline + 2 * matrix[:, 1],
                )):
                    if index:
                        self.assertEqual(page.mass.suffix().strip(), "mg")
                        page.mass.setValue(100.0)
                        page.radius.setValue(10 * index)
                    page.start.click()
                    stream_started()
                    self.assertFalse(page.capture.isEnabled())
                    self.assertIs(window.ui.contentStack.currentWidget(), page)
                    window._update_piezo_one_x(sample(values, weak=index == 0))
                    self.assertTrue(page.capture.isEnabled())
                    if index == 0:
                        self.assertIn("1X 较弱", page.status.text())
                    page.capture.click()
                    self.assertFalse(page.capture.isEnabled())
                    self.assertTrue(page.save.isEnabled())
                    self.assertFalse(page.save_model_button.isEnabled())
                    end_stream()
                    self.assertFalse(page.capture.isEnabled())
                    self.assertEqual(len(page.records), index+1)
                self.assertAlmostEqual(page.records["left_trial"]["trial_mass_g"], .1)
                self.assertAlmostEqual(page.records["right_trial"]["trial_mass_g"], .1)

                with patch(
                    "ui.pages.production_pages.QMessageBox.information"
                ):
                    page.save_model_button.click()

                saved = page.models_dir / "MODEL-TRIAL-01.json"
                self.assertTrue(saved.exists())
                self.assertEqual(len(page.calibration_models()), 1)
                index = window.ui.measurementTemplateComboBox.findText(
                    "MODEL-TRIAL-01（已标定）"
                )
                self.assertGreater(index, 0)
                window.ui.measurementTemplateComboBox.setCurrentIndex(index)
                selected = window.ui.measurementTemplateComboBox.currentData()
                self.assertTrue(selected["has_trial_calibration"])
                self.assertEqual(
                    window._selected_product_model_name(), "MODEL-TRIAL-01"
                )
                production = window.dual_plane_page
                self.assertIn("已载入标定", production.correction_status.text())
                self.assertEqual(production.left_mass_value.text(), "-- mg")
                window.ui.productIdEdit.setText("SN-A")
                window.ui.navigationList.setCurrentRow(0)
                window.ui.spectrumButton.click()
                stream_started()
                expected = np.array([.45, .62]) * np.exp(1j * np.deg2rad([35, 235]))
                values = -matrix @ expected
                window._update_piezo_one_x(sample(values, reference_hz=160.0))
                self.assertTrue(production.correction_preview)
                self.assertIn("转速超差估算", production.correction_status.text())
                self.assertIn("9600 RPM · 仅供查看", production.correction_status.text())
                self.assertIn("标定 9000 RPM（生产 ±5%） · 转速偏差 +6.67%", production.correction_status.text())
                self.assertIn("不在标定转速", production.correction_status.toolTip())
                self.assertIn("不用于 QC 或去重定位", window.ui.workflowStatusLabel.text())
                self.assertEqual(production.left_mass_value.text(), "≈45.000 mg")
                self.assertEqual(production.right_mass_value.text(), "≈31.000 mg")
                self.assertEqual(production.left_angle_value.text(), "≈215.0°")
                self.assertEqual(production.right_angle_value.text(), "≈55.0°")
                self.assertTrue(production.left_polar.estimated)
                # The first usable synchronous window can be weak; don't wait
                # for an older high-SNR window or keep an older estimate.
                for ratio, mass in ((.01, "≈0.450 mg"), (.005, "≈0.225 mg")):
                    window._update_piezo_one_x(sample(values * ratio, weak=True))
                    self.assertTrue(production.correction_preview)
                    self.assertEqual(production.left_mass_value.text(), mass)
                    self.assertEqual(production.left_angle_value.text(), "≈215.0°")
                    self.assertTrue(production.left_polar.estimated)
                    self.assertTrue(production.left.value_label.text().startswith("≈"))
                    self.assertIn("不用于 QC", window.ui.workflowStatusLabel.text())
                    self.assertIn("信噪比不足", production.correction_status.toolTip())
                window._update_piezo_one_x(sample(values, reference_hz=156.0))
                self.assertEqual(production.left_mass_value.text(), "45.000 mg")
                self.assertFalse(production.correction_preview)
                self.assertNotIn("转速超差", window.ui.workflowStatusLabel.text())
                window._update_piezo_one_x(sample(values))
                self.assertEqual(production.left_mass_value.text(), "45.000 mg")
                self.assertEqual(production.right_mass_value.text(), "31.000 mg")
                self.assertEqual(production.correction.currentText(), "去重修正")
                self.assertEqual(production.left_angle_value.text(), "215.0°")
                self.assertEqual(production.right_angle_value.text(), "55.0°")
                self.assertTrue(production.left_polar.clockwise)
                production.correction.setCurrentIndex(production.correction.findData(False))
                self.assertEqual(production.left_angle_value.text(), "35.0°")
                production.correction.setCurrentIndex(production.correction.findData(True))
                self.assertEqual(production.left_angle_value.text(), "215.0°")
                production.direction.setCurrentIndex(1)
                self.assertEqual(production.left_angle_value.text(), "145.0°")
                self.assertFalse(production.left_polar.clockwise)
                window._update_piezo_one_x(sample(values * .004, weak=True))
                self.assertTrue(production.correction_preview)
                self.assertEqual(production.left_mass_value.text(), "≈0.180 mg")
                self.assertIn("仅供查看", production.correction_status.text())
                window._expire_correction_window()
                self.assertEqual(production.left_mass_value.text(), "-- mg")
                window._update_piezo_one_x(sample(values))
                window._update_piezo_one_x(sample(values, synchronous=False))
                self.assertEqual(production.left_angle_value.text(), "--°")
                self.assertEqual(production.right_mass_value.text(), "-- mg")
                window._update_piezo_one_x(sample(np.zeros(2), weak=True))
                self.assertEqual(production.left_mass_value.text(), "≈0.000 mg")
                self.assertEqual(production.left_angle_value.text(), "无角度")
                self.assertIsNone(production.left_polar.angle)
                window._update_piezo_one_x(sample(-matrix @ (10 * expected)))
                self.assertEqual(production.left_mass_value.text(), "450.000 mg")
                self.assertEqual(production.left_angle_value.text(), "145.0°")
                self.assertIn("外推", production.correction_status.text())
                window.stop_acquisition()
                self.assertIsNone(window.indexing_page.job)
                window._stream_stopped()
                job = window.indexing_page.job
                self.assertEqual(job.sn, "SN-A")
                self.assertAlmostEqual(job.left.mass_mg, 450)
                self.assertAlmostEqual(job.left.angle_cw, 215)
                self.assertAlmostEqual(job.left.extrapolation_multiple, 4.5)
                self.assertAlmostEqual(job.right.extrapolation_multiple, 3.1)
                self.assertIn("外推", window.indexing_page.sides["left"].text())
                self.assertEqual(window.removal_store.load(), job)
                window.ui.spectrumButton.click()
                stream_started()
                window._update_piezo_one_x(sample(values * 1e-6, weak=True))
                self.assertTrue(production.correction_preview)
                preview = production.left_mass_value.text()
                self.assertEqual(preview, "≈4.5e-05 mg")
                window.stop_acquisition()
                window._stream_stopped()
                self.assertIsNone(window.indexing_page.job)
                self.assertEqual(production.left_mass_value.text(), preview)
                self.assertIn("保留本次弱信号估算", production.correction_status.text())
                self.assertIn("未交接去重", window.statusBar().currentMessage())
                self.assertEqual(window.removal_store.load(), job)
                window.ui.spectrumButton.click()
                stream_started()
                window._update_piezo_one_x(sample(values))
                window._update_piezo_one_x(sample(values, reference_hz=200.0))
                self.assertEqual(production.right_mass_value.text(), "≈31.000 mg")
                self.assertTrue(production.correction_preview)
                self.assertTrue(production.right_polar.angle_swing.includes_estimates)
                end_stream()
                self.assertIsNone(window.indexing_page.job)
                self.assertEqual(production.right_mass_value.text(), "≈31.000 mg")
                self.assertEqual(production.right_angle_value.text(), "≈305.0°")
                self.assertIn("保留本次转速超差估算", production.correction_status.text())
                self.assertIn("转速超差估算", window.ui.workflowStatusLabel.text())
                self.assertIn("未交接去重", window.statusBar().currentMessage())
                self.assertEqual(window.removal_store.load(), job)
                window.ui.spectrumButton.click()
                stream_started()
                window._update_piezo_one_x(sample(values * np.exp(1j * np.deg2rad(12))))
                window._update_piezo_one_x(sample(values))
                swing = production.left_polar.angle_swing
                self.assertIsNotNone(swing)
                self.assertAlmostEqual(swing.span_degrees, 12.0)
                window.stop_acquisition()
                self.assertIsNone(window.indexing_page.job)
                window._stream_stopped()
                self.assertIn("保留本次试测建议（SN-A", production.correction_status.text())
                self.assertEqual(production.left_mass_value.text(), "45.000 mg")
                self.assertEqual(production.left_polar.angle_swing, swing)
                self.assertEqual(window.indexing_page.job.sn, "SN-A")
                self.assertAlmostEqual(window.indexing_page.job.left.angle_cw, 215)
                self.assertAlmostEqual(window.indexing_page.job.right.angle_cw, 55)
                self.assertFalse(window.indexing_page.measurement_busy)
                with patch.object(window.indexer, "_lock_board", "001122334455"):
                    window.start_acquisition()
                    self.assertFalse(window._stream_starting)
                    self.assertIn("停止未确认", window.statusBar().currentMessage())
                window.ui.productIdEdit.setText("SN-B")
                self.assertEqual(production.left_mass_value.text(), "-- mg")
                self.assertIsNone(production.left_polar.angle_swing)
                self.assertIsNone(window.indexing_page.job)
                window.indexing_page.load_saved_button.click()
                self.assertEqual(window.indexing_page.job, window.removal_store.load())
                self.assertIn("上次保存（请核对 SN）：SN-A", window.indexing_page.job_info.text())
                self.assertFalse(window.indexing_page.position_buttons["left"].isEnabled())
                self.assertFalse(window.indexer.connected)

                window.ui.navigationList.setCurrentRow(2)
                self.assertEqual(page.stage.currentData(), "verification")
                page.mass.setValue(0)
                page.radius.setValue(0)
                page.start.click()
                stream_started()
                window._update_piezo_one_x(sample(values))
                self.assertTrue(page.capture.isEnabled())
                page.capture.click()
                end_stream()
                self.assertEqual(page.records["verification"]["trial_mass_g"], 0.0)
                self.assertEqual(page.records["verification"]["trial_radius_mm"], 0.0)
        finally:
            window.close()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
