"""Production support pages backed by real measurements and local files."""

from __future__ import annotations

import json
import math
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional
from uuid import uuid4

from PySide6.QtCore import QPointF, QRectF, QSettings, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from models.dual_plane_balance import (
    BalanceLimits, DEFAULT_PRODUCTION_SPEED_TOLERANCE, DEFAULT_TRIAL_SPEED_TOLERANCE,
    MAX_SPEED_TOLERANCE, MIN_SPEED_TOLERANCE, DualPlaneCorrection, InfluenceCalibration,
    SynchronousResponse,
)
from models.piezo_balance import Piezo1XResult, PiezoSettings
from models.sensors import (
    LABJACK_IEPE,
    PCB_352B_A1001,
    PCB_352B_SENSITIVITY_MV_PER_G,
    SensorProfile,
    sensor_profiles_from_config,
    sensor_profiles_to_dict,
)
from services.dual_plane_balance import (
    METHOD, REQUIRED_STAGES, SCHEMA_VERSION,
    build_calibration, calibration_metadata, correction_angle, speed_in_range,
    speed_range_message, synchronous_response,
)


RED = "#d5122d"
BLUE = "#1769aa"
AMBER = "#b45309"
ANGLE_SWING_WINDOWS = 6


def _heading(title: str, description: str) -> QVBoxLayout:
    layout = QVBoxLayout()
    title_label = QLabel(title)
    title_label.setObjectName("PageTitle")
    description_label = QLabel(description)
    description_label.setObjectName("PageHint")
    description_label.setWordWrap(True)
    layout.addWidget(title_label)
    layout.addWidget(description_label)
    return layout


def _panel() -> QFrame:
    return QFrame(objectName="supportPanel")


def _small_readout(value: float, decimals: int = 3) -> str:
    # Keep nonzero readings visible even when the normal format would round to zero.
    if 0 < abs(value) < 0.5 * 10 ** -decimals:
        return format(value, ".2g")
    return format(value, ".%df" % decimals)


class MetricCard(QFrame):
    def __init__(self, title: str, color: str, unit: str = "") -> None:
        super().__init__(objectName="supportCard")
        self.setMaximumHeight(82)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 7, 14, 7)
        layout.setSpacing(2)
        title_label = QLabel(title)
        title_label.setObjectName("supportCardTitle")
        row = QHBoxLayout()
        self.value_label = QLabel("--")
        self.value_label.setStyleSheet(
            "font-size:24px;font-weight:800;color:%s" % color
        )
        unit_label = self.unit_label = QLabel(unit)
        unit_label.setObjectName("supportUnit")
        row.addWidget(self.value_label)
        row.addWidget(unit_label, 0, Qt.AlignBottom)
        row.addStretch(1)
        layout.addWidget(title_label)
        layout.addLayout(row)

    def set_value(self, value: str) -> None:
        self.value_label.setText(value)


@dataclass(frozen=True)
class AngleSwing:
    start_degrees: float
    span_degrees: float
    window_count: int
    includes_estimates: bool

    @property
    def caption(self) -> str:
        start = round(self.start_degrees, 1) % 360.0
        end = round(self.start_degrees + self.span_degrees, 1) % 360.0
        return "近 %d 窗 · %.1f° → %.1f° · 跨度 %.1f°%s" % (
            self.window_count, start, end, self.span_degrees,
            " · 含估算" if self.includes_estimates else "",
        )


class PolarVectorWidget(QWidget):
    def __init__(self, title: str, color: str) -> None:
        super().__init__()
        self.title = title
        self.color = QColor(color)
        self.amplitude: Optional[float] = None
        self.angle: Optional[float] = None
        self.clockwise = False
        self.estimated = False
        self.angle_swing: Optional[AngleSwing] = None
        self.empty_text = "等待有效同步 1X"
        self.setMinimumSize(340, 340)

    def set_vector(
        self, amplitude: Optional[float], angle: Optional[float], *, clockwise: bool = False,
        estimated: bool = False, angle_swing: Optional[AngleSwing] = None,
    ) -> None:
        self.amplitude = amplitude
        self.angle = angle
        self.clockwise = clockwise
        self.estimated = estimated
        self.angle_swing = angle_swing if amplitude is not None and angle is not None else None
        self.setToolTip(
            "%s\n扇形表示近期读数的角度摆动，仅供观察，不用于去重定位。"
            % self.angle_swing.caption if self.angle_swing else ""
        )
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        # Reserve a line below the degree labels without shifting the plot
        # when there are not yet enough samples for a sector.
        radius = max(28.0, min(self.width() - 88, self.height() - 100) / 2)
        center = QPointF(self.width() / 2, self.height() / 2 + 4)
        swing = self.angle_swing
        if swing is not None and (sweep := round(swing.span_degrees * 16)):
            fill = QColor(self.color)
            fill.setAlpha(42)
            border = QColor(self.color)
            border.setAlpha(115)
            sign = -1 if self.clockwise else 1
            painter.save()
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0, Qt.DashLine if swing.includes_estimates else Qt.SolidLine))
            painter.drawPie(
                QRectF(center.x() - radius, center.y() - radius, 2 * radius, 2 * radius),
                sign * round(swing.start_degrees * 16),
                sign * sweep,
            )
            painter.restore()

        painter.setPen(QPen(QColor("#dfe3e8"), 1))
        for ratio in (0.25, 0.5, 0.75, 1.0):
            painter.drawEllipse(center, radius * ratio, radius * ratio)
        for degrees in range(0, 360, 45):
            angle = math.radians(degrees)
            painter.drawLine(
                center,
                QPointF(
                    center.x() + radius * math.cos(angle),
                    center.y() - radius * math.sin(angle),
                ),
            )
        painter.setPen(QColor("#667085"))
        painter.setFont(QFont("PingFang SC", 10))
        for text, dx, dy in (
            ("0°", radius + 10, 4),
            ("270°" if self.clockwise else "90°", -14, -radius - 8),
            ("180°", -radius - 42, 4),
            ("90°" if self.clockwise else "270°", -18, radius + 20),
        ):
            painter.drawText(QPointF(center.x() + dx, center.y() + dy), text)
        painter.setPen(QColor("#15171a"))
        painter.setFont(QFont("PingFang SC", 13, QFont.DemiBold))
        painter.drawText(QRectF(0, 8, self.width(), 24), Qt.AlignCenter, self.title)
        if swing is not None:
            painter.setPen(QColor(AMBER if swing.includes_estimates else "#667085"))
            painter.setFont(QFont("PingFang SC", 9))
            painter.drawText(
                QRectF(0, center.y() + radius + 23, self.width(), 19),
                Qt.AlignCenter,
                swing.caption,
            )
        if self.amplitude is None or self.angle is None:
            painter.setPen(QColor("#98a2b3"))
            painter.drawText(
                QRectF(0, center.y() - 12, self.width(), 24),
                Qt.AlignCenter,
                self.empty_text,
            )
            return
        angle = math.radians(-self.angle if self.clockwise else self.angle)
        tip = QPointF(
            center.x() + radius * 0.82 * math.cos(angle),
            center.y() - radius * 0.82 * math.sin(angle),
        )
        arrow_color = QColor(AMBER) if self.estimated else self.color
        painter.setPen(QPen(arrow_color, 3, Qt.DashLine if self.estimated else Qt.SolidLine))
        painter.drawLine(center, tip)
        head = QPolygonF([tip])
        for delta in (math.radians(155), math.radians(205)):
            head.append(
                QPointF(
                    tip.x() + 12 * math.cos(angle + delta),
                    tip.y() - 12 * math.sin(angle + delta),
                )
            )
        painter.setBrush(arrow_color)
        painter.drawPolygon(head)


class DualPlaneBalancePage(QWidget):
    """Real synchronized response view; correction stays blank until calibration."""

    def __init__(self) -> None:
        super().__init__()
        self.sensor_profiles = sensor_profiles_from_config()
        self.calibration: Optional[InfluenceCalibration] = None
        self.correction_result: Optional[DualPlaneCorrection] = None
        self._recent_corrections: deque[DualPlaneCorrection] = deque(maxlen=ANGLE_SWING_WINDOWS)
        self.speed_tolerance = DEFAULT_PRODUCTION_SPEED_TOLERANCE
        self._measurement: Optional[Piezo1XResult] = None
        self._held = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14, 18, 14)
        outer.setSpacing(12)
        controls = QHBoxLayout()
        controls.addLayout(
            _heading(
                "双面动平衡生产测试",
                "输入产品 SN、选择已标定型号并开始测量。默认显示左右校正面的建议去重角和质量。",
            ),
            1,
        )
        self.correction = QComboBox()
        self.correction.addItem("去重修正", True)
        self.correction.addItem("加重修正", False)
        self.direction = QComboBox()
        self.direction.addItem("顺时针角度", "cw")
        self.direction.addItem("逆时针角度", "ccw")
        self.direction.setToolTip("两面均从 A 端朝 B 端看；从标定的转子 0° 起数角度。")
        self.correction.setToolTip("加重和去重的位置相差 180°，使用型号对应面的校正半径。")
        controls.addWidget(self.correction)
        controls.addWidget(self.direction)
        outer.addLayout(controls)

        self.production_panel = _panel()
        production_box = QVBoxLayout(self.production_panel)
        production_box.setContentsMargins(14, 8, 14, 8)
        production_box.setSpacing(5)
        self.production_controls_layout = QHBoxLayout()
        self.production_controls_layout.setSpacing(8)
        production_box.addLayout(self.production_controls_layout)
        self.correction_status = QLabel()
        self.correction_status.setObjectName("PageHint")
        self.correction_status.setTextFormat(Qt.PlainText)
        self.correction_status.setWordWrap(True)
        self.correction_status.setStyleSheet("background: transparent;")
        production_box.addWidget(self.correction_status)
        outer.addWidget(self.production_panel)

        cards = QHBoxLayout()
        self.rpm = MetricCard("转子转速", RED, "RPM")
        self.left = MetricCard("左面 1X", BLUE, "mV")
        self.right = MetricCard("右面 1X", RED, "mV")
        self.phase = MetricCard("右相对左相位", AMBER, "°")
        for card in (self.rpm, self.left, self.right, self.phase):
            cards.addWidget(card, 1)
        outer.addLayout(cards)

        vectors = QHBoxLayout()
        left_panel = _panel()
        left_layout = QVBoxLayout(left_panel)
        self.left_polar = PolarVectorWidget("左校正面 A", BLUE)
        self.left_result = self._correction_result_panel(BLUE)
        self.left_angle_value = self.left_result[0]
        self.left_mass_value = self.left_result[1]
        self.left_note = QLabel()
        self.left_note.setObjectName("PageHint")
        left_layout.addWidget(self.left_polar, 1)
        left_layout.addLayout(self.left_result[2])
        left_layout.addWidget(self.left_note)
        right_panel = _panel()
        right_layout = QVBoxLayout(right_panel)
        self.right_polar = PolarVectorWidget("右校正面 B", RED)
        self.right_result = self._correction_result_panel(RED)
        self.right_angle_value = self.right_result[0]
        self.right_mass_value = self.right_result[1]
        self.right_note = QLabel()
        self.right_note.setObjectName("PageHint")
        right_layout.addWidget(self.right_polar, 1)
        right_layout.addLayout(self.right_result[2])
        right_layout.addWidget(self.right_note)
        vectors.addWidget(left_panel, 1)
        vectors.addWidget(right_panel, 1)
        outer.addLayout(vectors, 1)
        self.correction.currentIndexChanged.connect(self._render_planes)
        self.direction.currentIndexChanged.connect(self._render_planes)
        self.set_product_model(None)

    @staticmethod
    def _correction_result_panel(color: str):
        """Return visible production fields without inventing correction values."""
        layout = QHBoxLayout()
        layout.setSpacing(10)
        angle_box = QFrame(objectName="correctionResult")
        angle_box.setMaximumHeight(76)
        angle_layout = QVBoxLayout(angle_box)
        angle_layout.setContentsMargins(12, 5, 12, 5)
        angle_layout.setSpacing(1)
        angle_title = QLabel("测量角度")
        angle_title.setObjectName("correctionResultTitle")
        angle_value = QLabel("--°")
        angle_value.setObjectName("correctionResultValue")
        angle_value.setStyleSheet(
            "font-size:24px;font-weight:800;color:%s" % color
        )
        angle_layout.addWidget(angle_title)
        angle_layout.addWidget(angle_value)

        mass_box = QFrame(objectName="correctionResult")
        mass_box.setMaximumHeight(76)
        mass_layout = QVBoxLayout(mass_box)
        mass_layout.setContentsMargins(12, 5, 12, 5)
        mass_layout.setSpacing(1)
        mass_title = QLabel("建议校正质量")
        mass_title.setObjectName("correctionResultTitle")
        mass_value = QLabel("-- mg")
        mass_value.setObjectName("correctionResultValue")
        mass_value.setStyleSheet(
            "font-size:24px;font-weight:800;color:%s" % color
        )
        mass_layout.addWidget(mass_title)
        mass_layout.addWidget(mass_value)

        layout.addWidget(angle_box, 1)
        layout.addWidget(mass_box, 1)
        return angle_value, mass_value, layout, angle_title, mass_title

    def install_production_controls(
        self,
        product_label: QWidget,
        product_edit: QWidget,
        template_label: QWidget,
        template_combo: QWidget,
        start_button: QWidget,
        stop_button: QWidget,
        record_button: QWidget,
        export_button: QWidget,
        status_label: QWidget,
    ) -> None:
        """Move the single authoritative production controls onto this page."""
        product_label.setText("产品 SN")
        product_edit.setPlaceholderText("扫码或输入产品 SN")
        template_label.setText("产品型号")
        for widget in (
            product_label,
            product_edit,
            template_label,
            template_combo,
            start_button,
            stop_button,
            record_button,
            export_button,
        ):
            widget.setParent(self.production_panel)
            self.production_controls_layout.addWidget(widget)
        self.production_controls_layout.setStretch(1, 2)
        self.production_controls_layout.setStretch(3, 2)
        self.production_controls_layout.addStretch(1)
        status_label.setParent(self.production_panel)
        status_label.setMinimumWidth(190)
        self.production_controls_layout.addWidget(status_label)

    def set_sensor_profiles(self, profiles: Dict[str, SensorProfile]) -> None:
        self.sensor_profiles = profiles
        for side, card in (("left", self.left), ("right", self.right)):
            card.unit_label.setText(profiles[side].effective_unit)
        self._render_planes()

    def set_product_model(
        self, calibration: Optional[InfluenceCalibration], error: str = "",
    ) -> None:
        self.calibration = calibration
        self.clear_measurement()
        self.set_correction_result(None, error)

    def clear_measurement(self) -> None:
        self._held = False
        self._measurement = None
        self.correction_result = None
        self._recent_corrections.clear()
        for card in (self.rpm, self.left, self.right, self.phase):
            card.set_value("--")
        self._render_planes()

    def update_result(self, result: Piezo1XResult) -> None:
        if self._held:
            return
        self._measurement = result
        self.rpm.set_value("%.0f" % result.rpm if result.rpm else "--")
        vectors = {}
        for side, card in (("left", self.left), ("right", self.right)):
            channel = getattr(result, side)
            vector = channel.shaft_vector_v
            if (result.synchronous_fit_valid or result.shaft_angle_synchronous) and (
                vector is not None and all(map(math.isfinite, vector))
            ):
                vectors[side] = complex(*vector)
            profile = self.sensor_profiles[side]
            if channel.valid:
                card.set_value(_small_readout(profile.convert_amplitude(channel.amplitude_v)))
            elif side in vectors:
                card.set_value("≈" + _small_readout(profile.convert_amplitude(abs(vectors[side]))))
            else:
                card.set_value("--")
        if result.relative_phase_degrees is not None:
            self.phase.set_value("%+.1f" % result.relative_phase_degrees)
        elif vectors.get("left") and vectors.get("right"):
            left, right = vectors["left"], vectors["right"]
            phase = math.degrees(math.atan2(right.imag, right.real) - math.atan2(left.imag, left.real))
            self.phase.set_value("≈%+.1f" % ((phase + 180) % 360 - 180))
        else:
            self.phase.set_value("--")
        self._render_planes()

    @property
    def correction_preview(self) -> bool:
        return self.correction_result is not None and self.correction_result.preview_only

    def set_correction_result(
        self,
        result: Optional[DualPlaneCorrection],
        status: str = "",
        *,
        held: bool = False,
    ) -> None:
        self.correction_result = result
        self._held = result is not None and held
        if result is None:
            self._recent_corrections.clear()
        elif not held and self.calibration is not None:
            self._recent_corrections.append(result)
        if self.calibration is None:
            text = status or "未选已标定型号 · 仅显示振动响应"
        else:
            deviation = ""
            if result is not None and result.speed_reason:
                deviation = " · 转速偏差 %+.2f%%" % (
                    100 * (result.rpm / self.calibration.reference_rpm - 1.0)
                )
            text = "%s · 标定 %.0f RPM（生产 ±%g%%）%s · 从 A 端看，按标定%s转向与同一零位" % (
                status or "已载入标定，等待本次测量",
                self.calibration.reference_rpm, self.speed_tolerance * 100, deviation,
                "顺时针" if self.calibration.rotation == "cw" else "逆时针",
            )
            if self.calibration.speed_normalized:
                text += " · 转速平方补偿"
        warning = self.correction_preview or (result is not None and result.outside_trial_range)
        if result is not None and result.outside_trial_range:
            text += (
                " · 超过试重范围，估算不交接" if self.correction_preview else
                " · 超过试重范围为外推，定位和去重前请复核"
            )
        self.correction_status.setStyleSheet(
            "background: transparent;" + ("color: %s;" % AMBER if warning else "")
        )
        self.correction_status.setText(text)
        reasons = (result.speed_reason, result.weak_reason) if result is not None else ()
        self.correction_status.setToolTip("\n".join(filter(None, reasons)) or text)
        self._render_planes()

    def _recent_angle_swing(self, side: str, readout: str, remove: bool) -> Optional[AngleSwing]:
        if self.calibration is None:
            return None
        # Start from the same fixed convention for all samples so changing
        # add/remove or the displayed direction cannot change the coverage.
        angles = []
        includes_estimates = False
        for result in self._recent_corrections:
            plane = getattr(result, side)
            angle = correction_angle(plane, self.calibration.rotation, "cw", False, for_display=True)
            if angle is not None and math.isfinite(angle):
                angles.append(angle)
                includes_estimates |= result.preview_only or plane.addition_angle_along_rotation is None
        if len(angles) < 2:
            return None
        angles.sort()
        wrapped = angles + [angles[0] + 360.0]
        # The minimum covering sector is the complement of the largest gap.
        gap = max(range(len(angles)), key=lambda index: wrapped[index + 1] - wrapped[index])
        start = angles[(gap + 1) % len(angles)]
        span = max(0.0, 360.0 - (wrapped[gap + 1] - wrapped[gap]))
        if remove:
            start += 180.0
        if readout == "ccw":
            start = -(start + span)
        return AngleSwing(start % 360.0, span, len(angles), includes_estimates)

    def _render_planes(self) -> None:
        readout = self.direction.currentData()
        remove = bool(self.correction.currentData())
        action = "去重" if remove else "加重"
        correction = self.correction_result
        for index, (side, name, widgets, polar, note) in enumerate((
            ("left", "左校正面 A", self.left_result, self.left_polar, self.left_note),
            ("right", "右校正面 B", self.right_result, self.right_polar, self.right_note),
        )):
            angle_label, mass_label, _layout, angle_title, mass_title = widgets
            measured = getattr(self._measurement, side) if self._measurement is not None else None
            sync_angle = measured.shaft_phase_degrees if measured and measured.valid else None
            sync_text = "FIO3 同步角 %.1f°" % sync_angle if sync_angle is not None else "同步角 --°"
            mass_label.setText("-- mg")
            angle_label.setText("--°")
            mass_title.setText("建议%s质量" % action)
            if self.calibration is not None:
                angle_title.setText("建议%s角（从 A 端看）" % action)
                polar.title = "%s · %s位置" % (name, action)
                polar.empty_text = "等待有效校正结果"
                plane = getattr(correction, side) if correction else None
                radius = self.calibration.radius_mm[index]
                if plane:
                    angle = correction_angle(plane, self.calibration.rotation, readout, remove, for_display=True)
                    tiny_angle = angle is not None and plane.addition_angle_along_rotation is None
                    estimated = self.correction_preview or tiny_angle
                    approx = "≈" if estimated else ""
                    mass_label.setText(approx + _small_readout(plane.mass_mg) + " mg")
                    if estimated:
                        polar.title = "%s · %s估算" % (name, action)
                        mass_title.setText("估算%s质量" % action)
                        angle_title.setText("估算%s角（从 A 端看）" % action)
                    if angle is not None:
                        angle_label.setText(approx + "%.1f°" % (round(angle, 1) % 360.0))
                    else:
                        angle_label.setText("无角度")
                        polar.empty_text = "校正量为零，角度无定义"
                    polar.set_vector(
                        plane.mass_mg, angle, clockwise=readout == "cw", estimated=estimated,
                        angle_swing=self._recent_angle_swing(side, readout, remove),
                    )
                    if correction.preview_only:
                        if sync_angle is None:
                            sync_text = "FIO3 已同步"
                        quality = " · %s，仅供查看" % correction.preview_label
                    else:
                        quality = " · 量很小，角度仅供查看" if tiny_angle else ""
                    if plane.outside_trial_range:
                        quality += " · 试重不平衡量的 %.1f 倍（外推）" % plane.trial_multiple
                    note.setText("%s · 半径 %.3f mm · %s g·mm%s" % (
                        sync_text, radius, _small_readout(plane.magnitude_gmm, 4), quality,
                    ))
                else:
                    polar.set_vector(None, None, clockwise=readout == "cw")
                    note.setText("%s · 校正半径 %.3f mm" % (sync_text, radius))
            else:
                profile = self.sensor_profiles[side]
                angle_title.setText("同步角（非配重角）")
                polar.title = "%s · 同步响应" % name
                polar.empty_text = "等待有效同步 1X"
                polar.set_vector(
                    profile.convert_amplitude(measured.amplitude_v) if measured and measured.valid else None,
                    sync_angle,
                )
                if sync_angle is not None:
                    angle_label.setText("%.1f°" % sync_angle)
                note.setText("%s · 未使用标定，不建议加减重" % sync_text)


class TrialCalibrationPage(QWidget):
    """Capture one fresh synchronized response per run and publish a model."""

    start_requested = Signal()
    stop_requested = Signal()
    calibrations_changed = Signal()

    STAGES = (
        ("baseline", "① 无试重基线"),
        ("left_trial", "② 左面 0° 试重"),
        ("right_trial", "③ 右面 0° 试重"),
        ("verification", "④ 校正后复测"),
    )

    def __init__(self, data_dir: Path) -> None:
        super().__init__()
        self.data_dir = Path(data_dir)
        self.latest_result: Optional[Piezo1XResult] = None
        self.records: Dict[str, dict] = {}
        self._busy = False
        self._run_id: Optional[str] = None
        self._setup: Optional[dict] = None
        self._reading: Optional[SynchronousResponse] = None
        self._captured = False
        self.speed_tolerance = DEFAULT_TRIAL_SPEED_TOLERANCE
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)
        outer.addLayout(
            _heading(
                "试重标定",
                "同一转子、工装和转速，依次记录基线、只加左试重、只加右试重。"
                "每次换重须停稳转子，再开始一轮采集；“停止采集”不控制电机。",
            )
        )
        setup = _panel()
        form = QFormLayout(setup)
        form.setContentsMargins(18, 16, 18, 16)
        self.name = QLineEdit()
        self.name.setPlaceholderText("输入生产时要选择的产品型号")
        self.rotation = QComboBox()
        self.rotation.addItem("请选择标定时的实际转向", "")
        self.rotation.addItem("顺时针", "cw")
        self.rotation.addItem("逆时针", "ccw")
        self.rotation.setToolTip("两面统一从 A 端朝 B 端观察；各试重装在与转子零位标记对应的 0°。")
        self.stage = QComboBox()
        for key, label in self.STAGES:
            self.stage.addItem(label, key)
        self.mass = QDoubleSpinBox()
        self.mass.setRange(0, 100_000_000)
        self.mass.setDecimals(3)
        self.mass.setSingleStep(0.1)
        self.mass.setSuffix(" mg")
        self.mass.setToolTip("按 mg 输入实际试重质量，例如 2.3 mg 直接填 2.3。")
        self.radius = QDoubleSpinBox()
        self.radius.setRange(0, 100000)
        self.radius.setDecimals(3)
        self.radius.setSuffix(" mm")
        self.correction_radii = (QDoubleSpinBox(), QDoubleSpinBox())
        radii_row = QHBoxLayout()
        for label, box in zip(("左 A", "右 B"), self.correction_radii):
            box.setRange(0, 100000)
            box.setDecimals(3)
            box.setSuffix(" mm")
            box.setSpecialValueText("沿用该面试重半径")
            box.setToolTip("轴线到正式增减重位置的半径；保持 0 时沿用本面的试重半径。")
            radii_row.addWidget(QLabel(label))
            radii_row.addWidget(box)
        radii_row.addStretch()
        self.start = QPushButton("开始试重采集")
        self.start.setObjectName("Primary")
        self.start.clicked.connect(self._request_start)
        self.stop = QPushButton("停止采集")
        self.stop.setEnabled(False)
        self.stop.clicked.connect(self._request_stop)
        acquisition_buttons = QHBoxLayout()
        acquisition_buttons.addWidget(self.start)
        acquisition_buttons.addWidget(self.stop)
        acquisition_buttons.addStretch(1)
        self.capture = QPushButton("记录当前步骤")
        self.capture.clicked.connect(self.capture_current)
        self.save = QPushButton("保存草稿")
        self.save.clicked.connect(self.save_draft)
        self.save_model_button = QPushButton("保存为可选型号")
        self.save_model_button.setObjectName("Primary")
        self.save_model_button.clicked.connect(self.save_model)
        self.reset_button = QPushButton("新建标定")
        self.reset_button.clicked.connect(self._reset_records)
        buttons = QHBoxLayout()
        buttons.addWidget(self.capture)
        buttons.addWidget(self.save)
        buttons.addWidget(self.save_model_button)
        buttons.addWidget(self.reset_button)
        buttons.addStretch(1)
        form.addRow("产品型号", self.name)
        form.addRow("实际转向（从 A 端看）", self.rotation)
        form.addRow("采集控制", acquisition_buttons)
        form.addRow("当前步骤", self.stage)
        form.addRow("试重质量", self.mass)
        form.addRow("试重半径", self.radius)
        form.addRow("正式校正半径", radii_row)
        self.speed_limit_note = QLabel()
        self.speed_limit_note.setObjectName("PageHint")
        self.speed_limit_note.setWordWrap(True)
        self.set_speed_tolerance(self.speed_tolerance)
        form.addRow("标定转速条件", self.speed_limit_note)
        self.speed_normalization = QCheckBox("按转速平方折算到标定转速（仅工装验证后启用）")
        self.speed_normalization.setToolTip(
            "只适用于已验证在许可转速区间内响应幅值近似随转速平方变化、相位稳定的工装。"
            "标定与生产使用同一规则，转速容差不变。"
        )
        form.addRow("转速补偿", self.speed_normalization)
        self.trial_quality_warning = QLabel()
        self.trial_quality_warning.setWordWrap(True)
        self.trial_quality_warning.setStyleSheet(
            "color:#8d4b0b;background:#fff4d8;padding:6px;border-radius:4px"
        )
        self.trial_quality_warning.hide()
        form.addRow(self.trial_quality_warning)
        form.addRow(buttons)
        outer.addWidget(setup)

        self.table = QTableWidget(len(self.STAGES), 7)
        self.table.setHorizontalHeaderLabels(
            ["步骤", "转速 RPM", "左同步幅值 mV", "左同步角", "右同步幅值 mV", "右同步角", "记录时间"]
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for row, (_key, label) in enumerate(self.STAGES):
            self.table.setItem(row, 0, QTableWidgetItem(label))
        outer.addWidget(self.table, 1)
        self.status = QLabel("输入型号并确认实际转向；前三步录齐后可以保存，实际校正后再复测。")
        self.status.setObjectName("PageHint")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.stage.currentIndexChanged.connect(self._sync_controls)
        self.speed_normalization.toggled.connect(self._refresh_trial_warning)
        self._sync_controls()

    @property
    def drafts_dir(self) -> Path:
        return self.data_dir / "calibration_drafts"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "calibration_models"

    def _request_start(self) -> None:
        if self._busy or self._safe_name() is None:
            return
        if not self.rotation.currentData():
            QMessageBox.warning(self, "实际转向缺失", "请选择从 A 端朝 B 端看时的实际转向。")
            return
        stage = self.stage.currentData()
        order = [key for key, _label in self.STAGES]
        if any(key not in self.records for key in order[:order.index(stage)]):
            QMessageBox.warning(self, "请按顺序试重", "请先记录当前步骤之前的工况。")
            return
        if stage in ("left_trial", "right_trial"):
            self.mass.interpretText()
            self.radius.interpretText()
            if self.mass.value() <= 0 or self.radius.value() <= 0:
                QMessageBox.warning(self, "试重参数缺失", "请填写本面的实际试重质量和半径。")
                return
        self.status.setText("正在启动试重采集，请等待稳定转速和双路有效同步 1X。")
        self.start_requested.emit()

    def _request_stop(self) -> None:
        self.status.setText("正在停止试重采集…")
        self.stop_requested.emit()

    def set_acquisition_running(self, running: bool, setup: Optional[dict] = None) -> None:
        self._busy = running
        self._setup = setup if running else None
        self._run_id = uuid4().hex if self._setup is not None else None
        self._captured = False
        self.latest_result = None
        self._reading = None
        self._sync_controls()
        if self._run_id is not None:
            self.status.setText("等待本次采集产生新的双路同步 1X。")

    def invalidate_window(self, message: str) -> None:
        self._reading = None
        self.latest_result = None
        self.status.setText(message)
        self._sync_controls()

    def set_speed_tolerance(self, tolerance: float) -> None:
        self.speed_tolerance = tolerance
        self.speed_limit_note.setText("试重各步骤相对基线 ±%g%%，可在系统设置 → 动平衡限制调整。" % (
            tolerance * 100,
        ))

    def _sync_controls(self) -> None:
        is_trial = self.stage.currentData() in ("left_trial", "right_trial")
        for widget in (self.name, self.rotation):
            widget.setEnabled(not self._busy and not self.records)
        self.stage.setEnabled(not self._busy)
        self.mass.setEnabled(is_trial and not self._busy)
        self.radius.setEnabled(is_trial and not self._busy)
        for box in self.correction_radii:
            box.setEnabled(not self._busy)
        self.speed_normalization.setEnabled(not self._busy)
        self.start.setEnabled(not self._busy)
        self.stop.setEnabled(self._busy)
        self.capture.setEnabled(self._run_id is not None and not self._captured and self._reading is not None)
        self.reset_button.setEnabled(not self._busy and bool(self.records))
        self.save.setEnabled(bool(self.records))
        self.save.setToolTip("保存已记录的工况，不需要停止采集。")
        self.save_model_button.setEnabled(not self._busy and all(key in self.records for key in REQUIRED_STAGES))
        self.save_model_button.setToolTip("记录基线、左试重和右试重，停止采集后保存。")

    def set_result(self, result: Piezo1XResult, settings: PiezoSettings) -> bool:
        if self._run_id is None or self._captured:
            return False
        try:
            reading = synchronous_response(result, settings, for_trial=True)
            baseline = self.records.get("baseline")
            if baseline is not None and self.stage.currentData() != "baseline":
                if self._setup != baseline["setup"]:
                    raise ValueError("采集工况已变更，请在同样设置下采集，或新建标定")
                if not speed_in_range(reading.rpm, baseline["rpm"], self.speed_tolerance):
                    raise ValueError(speed_range_message(
                        reading.rpm, baseline["rpm"], self.speed_tolerance, "试重基线",
                    ))
        except ValueError as exc:
            self.invalidate_window("不能记录本步骤 · %s" % exc)
            return False
        self.latest_result = result
        self._reading = reading
        message = "当前 %.0f RPM，同步采集有效，可记录本步骤。" % reading.rpm
        if reading.weak_sides:
            message += " %s路 1X 较弱；保留测得的矢量，保存型号时检查试重带来的变化。" % "、".join(
                "左" if side == "left" else "右" for side in reading.weak_sides
            )
        self.status.setText(message)
        self._sync_controls()
        return True

    def capture_current(self) -> None:
        result = self.latest_result
        reading = self._reading
        if self._run_id is None or self._captured or result is None or reading is None:
            QMessageBox.warning(self, "不能记录", "请开始新一轮试重采集并等待有效同步 1X。")
            return
        stage = str(self.stage.currentData())
        is_trial = stage in ("left_trial", "right_trial")
        left, right = reading.voltage
        left_phase = math.degrees(math.atan2(left.imag, left.real)) % 360.0
        right_phase = math.degrees(math.atan2(right.imag, right.real)) % 360.0
        record = {
            "stage": stage,
            "run_id": self._run_id,
            "setup": self._setup,
            "timestamp": time.time(),
            "rpm": reading.rpm,
            "frequency_hz": result.synchronous_reference_hz,
            # Keep the on-disk schema and influence coefficients in g·mm.
            "trial_mass_g": self.mass.value() / 1000.0 if is_trial else 0.0,
            "trial_radius_mm": self.radius.value() if is_trial else 0.0,
            "left_amplitude_v": abs(left),
            "left_phase_degrees": left_phase,
            "right_amplitude_v": abs(right),
            "right_phase_degrees": right_phase,
            "synchronous_vector_v": [[value.real, value.imag] for value in reading.voltage],
            "noise_v": list(reading.noise_v),
            "weak_1x_sides": list(reading.weak_sides),
        }
        if stage != "verification":
            # A new trial invalidates any earlier post-correction observation.
            self.records.pop("verification", None)
            self._clear_table_row(len(self.STAGES) - 1)
        self.records[stage] = record
        self._captured = True
        self.latest_result = None
        self._reading = None
        row = [key for key, _label in self.STAGES].index(stage)
        values = (
            "%.0f" % reading.rpm,
            "%.4f" % (abs(left) * 1000),
            "弱信号" if "left" in reading.weak_sides else "%.1f°" % left_phase,
            "%.4f" % (abs(right) * 1000),
            "弱信号" if "right" in reading.weak_sides else "%.1f°" % right_phase,
            time.strftime("%F %T"),
        )
        for column, value in enumerate(values, 1):
            self.table.setItem(row, column, QTableWidgetItem(value))
        current_label = self.stage.currentText()
        if row + 1 < len(self.STAGES):
            self.stage.setCurrentIndex(row + 1)
            next_step = "；下一步为%s" % self.stage.currentText()
        else:
            next_step = ""
        follow_up = (
            "；前三步已齐，停止采集后可保存型号，复测可后补。"
            if stage == "right_trial" else "；停止采集后才能开始新一轮测量。"
        )
        self.status.setText("已记录%s%s%s" % (
            current_label, next_step if stage != "right_trial" else "", follow_up,
        ))
        self._refresh_trial_warning()
        self._sync_controls()

    def _clear_table_row(self, row: int) -> None:
        for column in range(1, self.table.columnCount()):
            self.table.takeItem(row, column)

    def _reset_records(self) -> None:
        if self._busy or QMessageBox.question(
            self, "新建试重标定", "只清空本次界面记录，已保存的草稿和型号不会删除。继续？",
        ) != QMessageBox.Yes:
            return
        self.records.clear()
        for row in range(len(self.STAGES)):
            self._clear_table_row(row)
        self.stage.setCurrentIndex(0)
        self.mass.setValue(0)
        self.radius.setValue(0)
        for box in self.correction_radii:
            box.setValue(0)
        self.speed_normalization.setChecked(False)
        self._refresh_trial_warning()
        self.status.setText("已清空本次记录，请核对型号和转向后重测基线。")
        self._sync_controls()

    def _safe_name(self) -> Optional[str]:
        name = self.name.text().strip()
        if not name:
            QMessageBox.warning(self, "型号缺失", "请填写产品型号。")
            return None
        safe = "".join(
            ch if ch.isalnum() or ch in "._-" else "_" for ch in name
        ).strip("._-")
        if not safe:
            QMessageBox.warning(self, "型号无效", "产品型号中没有可用于文件名的字符。")
            return None
        return safe

    def _payload(self, state: str) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "record_kind": "trial_calibration",
            "name": self.name.text().strip(),
            "state": state,
            "method": METHOD,
            "speed_normalized": self.speed_normalization.isChecked(),
            "rotation_from_a": self.rotation.currentData(),
            "correction_radius_mm": [box.value() for box in self.correction_radii],
            "records": self.records,
            "updated_at": time.time(),
        }

    @staticmethod
    def _write_payload(target: Path, payload: dict) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
        temporary.replace(target)

    def save_draft(self) -> None:
        safe = self._safe_name()
        if safe is None:
            return
        if not self.records:
            QMessageBox.warning(self, "暂无数据", "请先记录至少一个真实测量工况。")
            return
        target = self.drafts_dir / (safe + ".json")
        try:
            self._write_payload(target, self._payload("draft"))
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "草稿保存失败", str(exc))
            return
        QMessageBox.information(self, "标定草稿已保存", str(target))

    def _build_current_calibration(self) -> InfluenceCalibration:
        return build_calibration(
            self.records, tuple(box.value() for box in self.correction_radii),
            self.rotation.currentData(), trial_speed_tolerance=self.speed_tolerance,
            speed_normalized=self.speed_normalization.isChecked(),
        )

    def _show_trial_warning(self, warnings: tuple[str, ...]) -> None:
        self.trial_quality_warning.setText(" ".join(warnings))
        self.trial_quality_warning.setVisible(bool(warnings))

    def _refresh_trial_warning(self) -> None:
        try:
            warnings = self._build_current_calibration().trial_warnings
        except (KeyError, TypeError, ValueError):
            warnings = ()
        self._show_trial_warning(warnings)

    def save_model(self) -> None:
        """Publish only a validated influence matrix and its capture evidence."""
        if self._busy:
            return
        safe = self._safe_name()
        if safe is None:
            return
        for box in self.correction_radii:
            box.interpretText()
        try:
            calibration = self._build_current_calibration()
        except (KeyError, TypeError, ValueError) as exc:
            self.status.setText("不能建立标定：%s" % exc)
            QMessageBox.warning(self, "标定未保存", str(exc))
            return
        self._show_trial_warning(calibration.trial_warnings)
        if calibration.trial_warnings and QMessageBox.question(
            self, "试重增量偏弱",
            "\n".join(calibration.trial_warnings) +
            "\n建议检查同转速重复性，必要时用合规试重重测。仍要保存这个型号吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        target = self.models_dir / (safe + ".json")
        payload = self._payload("calibrated")
        payload["calibration"] = calibration_metadata(calibration)
        try:
            if target.exists() and QMessageBox.question(
                self, "覆盖型号标定", "保存会替换现有标定文件：\n%s\n确认继续？" % target,
            ) != QMessageBox.Yes:
                return
            self._write_payload(target, payload)
        except (OSError, ValueError) as exc:
            self.status.setText("标定文件未保存：%s" % exc)
            QMessageBox.warning(self, "标定保存失败", str(exc))
            return
        self.calibrations_changed.emit()
        self.status.setText(
            "型号已保存 · %.0f RPM · 左半径 %.3f mm／右半径 %.3f mm · 条件数 %.2f · %s。"
            "可选型号试测，实际校正后须复测。" % (
                calibration.reference_rpm, *calibration.radius_mm, calibration.condition_number,
                "已启用转速平方补偿" if calibration.speed_normalized else "未启用转速平方补偿",
            )
        )
        QMessageBox.information(
            self,
            "试重型号已保存",
            "已保存影响系数，生产页选择该型号即可试测。\n%s" % target,
        )

    def calibration_models(self) -> list:
        """Return valid published model captures; malformed files are ignored."""
        if not self.models_dir.exists():
            return []
        records = []
        for path in sorted(self.models_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                isinstance(payload, dict)
                and payload.get("record_kind") == "trial_calibration"
                and payload.get("name")
                and isinstance(payload.get("records"), dict)
            ):
                records.append(payload)
        return records


class TemplateQcPage(QWidget):
    templates_changed = Signal()

    def __init__(self, data_dir: Path) -> None:
        super().__init__()
        self.path = Path(data_dir) / "measurement_templates.json"
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)
        outer.addLayout(
            _heading(
                "测量模板与 QC",
                "为不同产品保存目标转速、稳定容差、平均次数和两路 1X 电压上限。未完成试重标定前，阈值单位保持 mV。",
            )
        )
        body = QHBoxLayout()
        list_panel = _panel()
        list_layout = QVBoxLayout(list_panel)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["模板", "目标 RPM", "转速容差", "左限值 mV", "右限值 mV", "平均次数"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        list_layout.addWidget(self.table)
        body.addWidget(list_panel, 2)
        edit_panel = _panel()
        form = QFormLayout(edit_panel)
        form.setContentsMargins(18, 18, 18, 18)
        self.name = QLineEdit()
        self.rpm = QSpinBox(); self.rpm.setRange(1, 200000); self.rpm.setValue(9000)
        self.tolerance = QDoubleSpinBox(); self.tolerance.setRange(0.1, 50); self.tolerance.setValue(2); self.tolerance.setSuffix(" %")
        self.left_limit = QDoubleSpinBox(); self.left_limit.setRange(0, 100000); self.left_limit.setDecimals(3); self.left_limit.setSuffix(" mV")
        self.right_limit = QDoubleSpinBox(); self.right_limit.setRange(0, 100000); self.right_limit.setDecimals(3); self.right_limit.setSuffix(" mV")
        self.average = QSpinBox(); self.average.setRange(1, 100); self.average.setValue(5)
        self.delay = QDoubleSpinBox(); self.delay.setRange(0, 120); self.delay.setValue(3); self.delay.setSuffix(" s")
        save = QPushButton("保存模板")
        save.setObjectName("Primary")
        save.clicked.connect(self.save_template)
        for label, widget in (("模板名称", self.name), ("目标转速", self.rpm), ("允许波动", self.tolerance),
                              ("左 1X 上限", self.left_limit), ("右 1X 上限", self.right_limit),
                              ("测量平均次数", self.average), ("启动后等待", self.delay)):
            form.addRow(label, widget)
        form.addRow(save)
        body.addWidget(edit_panel, 1)
        outer.addLayout(body, 1)
        self.refresh()

    def _load(self) -> list:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def records(self) -> list:
        return self._load()

    def save_template(self) -> None:
        name = self.name.text().strip()
        if not name:
            QMessageBox.warning(self, "模板名称缺失", "请填写模板名称。")
            return
        records = [item for item in self._load() if item.get("name") != name]
        records.append({
            "name": name, "target_rpm": self.rpm.value(), "speed_tolerance_percent": self.tolerance.value(),
            "left_limit_mv": self.left_limit.value(), "right_limit_mv": self.right_limit.value(),
            "average_count": self.average.value(), "start_delay_seconds": self.delay.value(),
            "updated_at": time.time(),
        })
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)
        self.refresh()
        self.templates_changed.emit()
        QMessageBox.information(self, "模板已保存", "模板已保存；只有填写非零阈值后才适合做 QC 判定。")

    def refresh(self) -> None:
        records = self._load()
        self.table.setRowCount(len(records))
        for row, item in enumerate(records):
            values = (item.get("name", ""), item.get("target_rpm", ""),
                      "%s%%" % item.get("speed_tolerance_percent", ""), item.get("left_limit_mv", ""),
                      item.get("right_limit_mv", ""), item.get("average_count", ""))
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(str(value)))


class HistoryPage(QWidget):
    def __init__(self, exports_dir: Path) -> None:
        super().__init__()
        self.exports_dir = Path(exports_dir)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)
        heading = QHBoxLayout()
        heading.addLayout(_heading("测试记录", "读取真实记录目录和元数据，不生成示例记录。"), 1)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.refresh)
        heading.addWidget(refresh)
        outer.addLayout(heading)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["时间", "工件编号", "记录类型", "原始数据", "频谱", "目录"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        outer.addWidget(self.table, 1)
        self.refresh()

    def refresh(self) -> None:
        records = []
        if self.exports_dir.exists():
            for directory in self.exports_dir.iterdir():
                if not directory.is_dir():
                    continue
                metadata_path = directory / "measurement_metadata.json"
                metadata = {}
                if metadata_path.exists():
                    try:
                        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        metadata = {}
                files = metadata.get("files", {})
                raw = directory / str(files.get("raw", "piezo_left_right_raw.csv"))
                fft = directory / str(files.get("spectrum", "piezo_left_right_fft.csv"))
                if not raw.exists():
                    raw = next(iter(directory.glob("*piezo_left_right_raw.csv")), raw)
                if not fft.exists():
                    fft = next(iter(directory.glob("*piezo_left_right_fft*.csv")), fft)
                if not (metadata_path.exists() or raw.exists() or fft.exists()):
                    continue
                record_type = metadata.get("record_type", "continuous_recording")
                kind = (
                    "当前数据导出" if record_type == "current_data_export" else
                    "固定时长记录" if record_type == "fixed_duration_recording" else
                    "连续记录（旧版）"
                )
                records.append((directory.stat().st_mtime, metadata.get("product_id", ""),
                                kind,
                                raw.exists(), fft.exists(), directory))
        records.sort(reverse=True, key=lambda item: item[0])
        self.table.setRowCount(len(records))
        for row, (stamp, product, kind, raw, fft, directory) in enumerate(records):
            values = (time.strftime("%F %T", time.localtime(stamp)), product or "未填写", kind,
                      "有" if raw else "无", "有" if fft else "无", str(directory))
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))


class SystemSettingsPage(QWidget):
    open_analysis_settings = Signal()
    sensor_settings_changed = Signal(object)
    balance_limits_changed = Signal(object)

    def __init__(
        self, config: dict, sensor_profiles: Dict[str, SensorProfile] = None,
        balance_limits: Optional[BalanceLimits] = None,
    ) -> None:
        super().__init__()
        self.sensor_profiles = sensor_profiles or sensor_profiles_from_config(
            config.get("process", {}).get("sensors", {})
        )
        self.sensor_controls = {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)
        outer.addLayout(_heading("系统设置", "当前页面展示真实硬件配置；1X 质量门和同步补偿通过现有参数对话框修改并持久化。"))
        tabs = QTabWidget()
        hardware = QWidget()
        form = QFormLayout(hardware)
        device = config["devices"]["acquisition_device"]
        channels = device["channels"]
        ni = device.get("ni9234", {})
        optical_speed_label = (
            "DIO-EF 诊断，原始 ÷ %s" % device.get("optical_frequency_divisor", 1)
            if device.get("poll_hardware_pulses_in_piezo", False) else "同流下降沿，不使用 EF 除数"
        )
        for label, value in (("采集设备", "LabJack T7；仅选择 NI-9234 输入时启用 NI"), ("T7 左振动输入", channels["piezo_left"]),
                             ("T7 右振动输入", channels["piezo_right"]), ("转子光电", channels["motor_hall"]),
                             ("同步扫描率", "%.1f kScan/s" % (float(device["piezo_scan_rate"]) / 1000.0)),
                             ("光电测频来源", optical_speed_label),
                             ("NI 模块", ni.get("module", "cDAQ1Mod1")),
                             ("NI 左/右通道", "%s / %s" % (ni.get("left_channel", "ai0"), ni.get("right_channel", "ai1"))),
                             ("NI IEPE 激励", "%.1f mA" % float(ni.get("iepe_current_ma", 2.0)))):
            field = QLineEdit(str(value)); field.setReadOnly(True); form.addRow(label, field)
        tabs.addTab(hardware, "硬件与通道")

        sensors = QWidget()
        sensors_layout = QVBoxLayout(sensors)
        sensor_note = QLabel(
            "左右输入可以独立设置。352B 接 A1001，调理器电压输出直接接 T7，"
            "光电仍接 FIO3；不经过原压电放大板。352B 在 ×1 时标称 1000 mV/g，"
            "有校准证书可分别填写。换传感器或调理增益后需重新试重。"
        )
        sensor_note.setObjectName("PageHint")
        sensor_note.setWordWrap(True)
        sensors_layout.addWidget(sensor_note)
        groups = QHBoxLayout()
        channels = device["channels"]
        for side, title, channel in (
            ("left", "左侧传感器", channels["piezo_left"]),
            ("right", "右侧传感器", channels["piezo_right"]),
        ):
            group = QGroupBox("%s · %s" % (title, channel))
            form = QFormLayout(group)
            sensor_type = QComboBox()
            sensor_type.addItem("压电陶瓷（经放大板）", "piezo")
            sensor_type.addItem("IEPE 加速度传感器（NI-9234）", "accelerometer")
            sensor_type.addItem("IEPE 加速度（A1001 → LabJack T7）", LABJACK_IEPE)
            sensor_type.addItem("未安装 / 不参与分析", "disabled")
            model = QComboBox()
            model.setEditable(True)
            model.lineEdit().setPlaceholderText("选择预设或填写厂家与型号")
            sensitivity = QDoubleSpinBox()
            sensitivity.setRange(0.0, 1000000.0)
            sensitivity.setDecimals(6)
            sensitivity.setSuffix(" mV/g")
            sensitivity.setSpecialValueText("请输入灵敏度")
            sensitivity.setToolTip("外置 IEPE：输入调理后到达 T7 的每 g 毫伏数。×1 时使用传感器证书值。")
            display_unit = QComboBox()
            for unit in ("mV", "g", "m/s²"):
                display_unit.addItem(unit, unit)
            polarity = QComboBox()
            polarity.addItem("正向（相位不变）", 1)
            polarity.addItem("反向（相位 +180°）", -1)
            form.addRow("类型", sensor_type)
            form.addRow("型号", model)
            form.addRow("灵敏度", sensitivity)
            form.addRow("显示单位", display_unit)
            form.addRow("安装/极性", polarity)
            self.sensor_controls[side] = {
                "type": sensor_type,
                "model": model,
                "sensitivity": sensitivity,
                "unit": display_unit,
                "polarity": polarity,
            }
            sensor_type.currentIndexChanged.connect(
                lambda _index, selected=side: self._sensor_type_changed(selected, reset=True)
            )
            groups.addWidget(group, 1)
        sensors_layout.addLayout(groups)
        action = QHBoxLayout()
        save_sensors = QPushButton("保存并应用传感器设置")
        save_sensors.setObjectName("Primary")
        save_sensors.clicked.connect(self._save_sensor_settings)
        use_352b = QPushButton("两侧选用 352B + A1001")
        use_352b.clicked.connect(self._select_352b_both)
        self.sensor_status = QLabel()
        self.sensor_status.setObjectName("PageHint")
        action.addWidget(use_352b)
        action.addWidget(save_sensors)
        action.addWidget(self.sensor_status, 1)
        sensors_layout.addLayout(action)
        sensors_layout.addStretch(1)
        tabs.addTab(sensors, "左右传感器")
        self.set_sensor_profiles(self.sensor_profiles)

        analysis = QWidget()
        analysis_layout = QVBoxLayout(analysis)
        note = QLabel("候选 1X 搜索范围、PPR、转速质量门、SNR、饱和判定和同步延迟使用真实采集线程中的同一份参数。")
        note.setWordWrap(True)
        button = QPushButton("打开 1X 测量参数")
        button.setObjectName("Primary")
        button.clicked.connect(self.open_analysis_settings)
        analysis_layout.addWidget(note)
        analysis_layout.addWidget(button, 0, Qt.AlignLeft)
        analysis_layout.addStretch(1)
        tabs.addTab(analysis, "分析参数")

        limits = QWidget()
        limits_layout = QVBoxLayout(limits)
        limits_note = QLabel(
            "这里比较不同工况的平均转速。分析窗内转频与 FIO3 周期波动仍由「1X 测量参数」控制。"
            "校正建议以标定转速附近为准；经常在另一转速测试时，建议在该转速重新标定。"
        )
        limits_note.setWordWrap(True)
        limits_layout.addWidget(limits_note)
        limit_form = QFormLayout()
        self.balance_limit_fields = {}
        for key, title, tooltip in (
            ("production_speed_tolerance", "生产：相对标定转速", "超出范围时角度和质量仍显示为估算，不用于 QC 或去重定位。"),
            ("trial_speed_tolerance", "标定：各步骤相对基线", "用于记录及保存型号；已保存的标定保留当时的阈值。"),
        ):
            field = QDoubleSpinBox()
            field.setDecimals(1)
            field.setRange(MIN_SPEED_TOLERANCE * 100, MAX_SPEED_TOLERANCE * 100)
            field.setSingleStep(0.5)
            field.setPrefix("±")
            field.setSuffix(" %")
            field.setKeyboardTracking(False)
            field.setToolTip(tooltip)
            limit_form.addRow(title, field)
            self.balance_limit_fields[key] = field
        limits_layout.addLayout(limit_form)
        limit_actions = QHBoxLayout()
        self.save_balance_limits = QPushButton("保存并应用转速限制")
        self.save_balance_limits.setObjectName("Primary")
        self.save_balance_limits.clicked.connect(self._save_balance_limits)
        self.balance_limits_status = QLabel()
        self.balance_limits_status.setObjectName("PageHint")
        self.balance_limits_status.setWordWrap(True)
        limit_actions.addWidget(self.save_balance_limits)
        limit_actions.addWidget(self.balance_limits_status, 1)
        limits_layout.addLayout(limit_actions)
        limits_layout.addStretch(1)
        tabs.addTab(limits, "动平衡限制")
        self.set_balance_limits(balance_limits or BalanceLimits())
        outer.addWidget(tabs, 1)

    def set_balance_limits(self, limits: BalanceLimits) -> None:
        for key, field in self.balance_limit_fields.items():
            field.setValue(getattr(limits, key) * 100)

    def set_balance_limits_editable(self, editable: bool) -> None:
        for field in self.balance_limit_fields.values():
            field.setEnabled(editable)
        self.save_balance_limits.setEnabled(editable)
        self.balance_limits_status.setText("" if editable else "采集中，停止后可修改。")

    def _save_balance_limits(self) -> None:
        values = {}
        for key, field in self.balance_limit_fields.items():
            field.interpretText()
            values[key] = field.value() / 100
        self.balance_limits_changed.emit(BalanceLimits.from_dict(values))

    def _select_352b_both(self) -> None:
        for controls in self.sensor_controls.values():
            selector = controls["type"]
            selector.setCurrentIndex(selector.findData(LABJACK_IEPE))
        self.sensor_status.setText("确认两侧灵敏度后，点击保存并应用。")

    def _sensor_type_changed(self, side: str, *, reset: bool = False) -> None:
        controls = self.sensor_controls[side]
        sensor_type = str(controls["type"].currentData())
        current_model = "" if reset else controls["model"].currentText().strip()
        presets = {
            "piezo": ["压电陶瓷 + 现有放大板"],
            "accelerometer": [
                "PCB 353B15（IEPE，NI-9234）",
                "通用 IEPE 加速度传感器（NI-9234）",
            ],
            LABJACK_IEPE: [PCB_352B_A1001, "通用 IEPE + 外置调理器"],
            "disabled": [],
        }[sensor_type]
        controls["model"].blockSignals(True)
        controls["model"].clear()
        controls["model"].addItems(presets)
        if current_model and current_model not in presets:
            controls["model"].addItem(current_model)
        controls["model"].setCurrentText(
            current_model or (presets[0] if presets else "")
        )
        controls["model"].blockSignals(False)
        accelerometer = sensor_type in ("accelerometer", LABJACK_IEPE)
        enabled = sensor_type != "disabled"
        controls["model"].setEnabled(enabled)
        controls["sensitivity"].setEnabled(accelerometer)
        controls["unit"].setEnabled(accelerometer)
        controls["polarity"].setEnabled(enabled)
        if accelerometer and reset:
            controls["sensitivity"].setValue(
                PCB_352B_SENSITIVITY_MV_PER_G if sensor_type == LABJACK_IEPE else 10.0
            )
            controls["unit"].setCurrentIndex(controls["unit"].findData("g"))
        if not accelerometer:
            controls["sensitivity"].setValue(0.0)
            controls["unit"].setCurrentIndex(controls["unit"].findData("mV"))
        if reset:
            controls["polarity"].setCurrentIndex(controls["polarity"].findData(1))

    def set_sensor_profiles(self, profiles: Dict[str, SensorProfile]) -> None:
        self.sensor_profiles = profiles
        for side, profile in profiles.items():
            controls = self.sensor_controls[side]
            selector = controls["type"]
            old_blocked = selector.blockSignals(True)
            selector.setCurrentIndex(selector.findData(
                LABJACK_IEPE if profile.uses_external_iepe else profile.sensor_type
            ))
            selector.blockSignals(old_blocked)
            controls["model"].setCurrentText(profile.model)
            controls["sensitivity"].setValue(profile.sensitivity_mv_per_g)
            controls["unit"].setCurrentIndex(
                controls["unit"].findData(profile.display_unit)
            )
            controls["polarity"].setCurrentIndex(
                controls["polarity"].findData(profile.polarity)
            )
            self._sensor_type_changed(side)

    def _save_sensor_settings(self) -> None:
        values = {}
        try:
            for side, controls in self.sensor_controls.items():
                controls["sensitivity"].interpretText()
                mode = str(controls["type"].currentData())
                profile = SensorProfile(
                    sensor_type="accelerometer" if mode == LABJACK_IEPE else mode,
                    input_source=LABJACK_IEPE if mode == LABJACK_IEPE else "",
                    model=controls["model"].currentText().strip(),
                    sensitivity_mv_per_g=float(controls["sensitivity"].value()),
                    display_unit=str(controls["unit"].currentData()),
                    polarity=int(controls["polarity"].currentData()),
                )
                profile.validate()
                values[side] = profile.to_dict()
            profiles = sensor_profiles_from_config(values)
        except ValueError as exc:
            self.sensor_status.setText(str(exc))
            return
        self.sensor_profiles = profiles
        self.sensor_settings_changed.emit(sensor_profiles_to_dict(profiles))
        active = [
            ("左" if side == "left" else "右") + "=" + (
                "外置 IEPE → T7" if profile.uses_external_iepe else profile.type_label
            )
            for side, profile in profiles.items() if profile.enabled
        ]
        self.sensor_status.setText("已应用：" + "，".join(active))


class AccessPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)
        outer.addLayout(_heading("用户与权限", "保存本机操作员身份和角色。密码哈希、登录锁定和服务端权限尚未接入，当前不把角色显示当作安全控制。"))
        table = QTableWidget(3, 5)
        table.setHorizontalHeaderLabels(["角色", "实时测量", "模板与 QC", "硬件设置", "审计要求"])
        rows = (("操作员", "允许", "只读", "禁止", "记录姓名和时间"),
                ("QC 管理员", "允许", "允许", "只读", "记录参数修改"),
                ("系统管理员", "允许", "允许", "允许", "完整记录"))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(value))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        outer.addWidget(table)
        panel = _panel()
        form = QFormLayout(panel)
        self.operator = QLineEdit()
        self.role = QComboBox(); self.role.addItems(["操作员", "QC 管理员", "系统管理员"])
        save = QPushButton("保存本机身份")
        save.clicked.connect(self.save)
        form.addRow("当前用户名", self.operator)
        form.addRow("当前角色", self.role)
        form.addRow(save)
        outer.addWidget(panel)
        outer.addStretch(1)
        settings = QSettings("Boreasa", "DynamicBalancingTest")
        self.operator.setText(str(settings.value("operator/name", "调试员")))
        self.role.setCurrentText(str(settings.value("operator/role", "系统管理员")))

    def save(self) -> None:
        settings = QSettings("Boreasa", "DynamicBalancingTest")
        settings.setValue("operator/name", self.operator.text().strip())
        settings.setValue("operator/role", self.role.currentText())
        settings.sync()
        QMessageBox.information(self, "已保存", "本机操作员身份已保存；当前版本尚未启用密码权限强制。")


class LogPage(QWidget):
    def __init__(self, log_path: Path) -> None:
        super().__init__()
        self.log_path = Path(log_path)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)
        heading = QHBoxLayout()
        heading.addLayout(_heading("系统日志", "查看真实程序日志；不插入演示事件。"), 1)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.refresh)
        heading.addWidget(refresh)
        outer.addLayout(heading)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        outer.addWidget(self.text, 1)
        self.refresh()

    def refresh(self) -> None:
        try:
            content = self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else "暂无日志。"
        except OSError as exc:
            content = "日志读取失败：%s" % exc
        self.text.setPlainText(content[-200000:])
        cursor = self.text.textCursor()
        cursor.movePosition(QTextCursor.End)
        self.text.setTextCursor(cursor)

