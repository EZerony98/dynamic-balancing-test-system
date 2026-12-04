"""Operator page for attended, low-speed removal positioning."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from drivers.esp32_indexer import Esp32Indexer
from services.rotor_indexing import shortest_travel_from_zero


FAULTS = {
    "bad_period": "连续零位间的步数不对。检查每圈步数、传动打滑或重复触发。",
    "bad_target": "目标角度或方向无效。",
    "interlock": "定位许可未闭合或中途断开。先检查硬件安全回路。",
    "jog_disabled": "固件未选空载点动，或每圈步数未配置。",
    "jog_permit_check": "本次连接未见真实 IN1 许可断开。请核验步进台许可回路，不要短接。",
    "link": "串口心跳中断。",
    "manual_zero": "手动零位已失效。将白线重新对准基准后再设零。",
    "moving_at_start": "驱动准备时零位信号已变化。先确认转子停稳、排查光电抖动。",
    "no_mark": "限定步数内未找到零位。检查光电、极性、标记和传动。",
    "not_configured": "固件尚未启用驱动或步进参数未确认。",
    "reference_mode": "固件与所选定零方式不匹配。",
    "serial": "串口数据异常。",
    "timeout": "定位超时。",
    "unexpected_move": "定位过程中收到意外指令。",
}
DIRECTIONS = {"cw": "顺时针", "ccw": "逆时针"}


def label(text="", name="PageHint"):
    result = QLabel(text)
    result.setObjectName(name)
    result.setWordWrap(True)
    result.setTextFormat(Qt.PlainText)
    return result


class RotorIndexingPage(QWidget):
    load_saved_requested = Signal()
    PLANES = (
        ("left", "左校正面 A", "定位 A 面"),
        ("right", "右校正面 B", "定位 B 面"),
    )

    def __init__(self, driver: Esp32Indexer):
        super().__init__()
        self.driver = driver
        self.job = None
        self._restored_job = False
        self._saved_job_available = False
        self._fixture_key = None
        self._last_motion = None
        self._last_jog = False
        self.measurement_busy = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)
        layout.addWidget(label("去重定位", "PageTitle"))
        layout.addWidget(label(
            "独立低速工位：载入同一工件的结果，将转子装到步进并对准测量白线，"
            "点「手动设零」再定位 A 或 B 面。换面须重新对准白线，不自动找零。"
        ))

        serial_panel = QFrame(objectName="supportPanel")
        serial_layout = QVBoxLayout(serial_panel)
        layout.addWidget(serial_panel)
        ports = QHBoxLayout()
        ports.addWidget(label("ESP32 定位串口", "supportCardTitle"))
        self.port = QComboBox()
        self.port.setToolTip("默认选板载 USB-C 的 CH340 串口；H2 模式请选择外接适配器。")
        ports.addWidget(self.port, 1)
        self.refresh_button = QPushButton("刷新串口")
        self.connect_button = QPushButton("连接")
        ports.addWidget(self.refresh_button)
        ports.addWidget(self.connect_button)
        serial_layout.addLayout(ports)
        self.signals = label()
        serial_layout.addWidget(self.signals)
        serial_layout.addWidget(label(
            "默认使用板载 USB-C（CH340，115200）。若使用外接 H2，请让固件也选 h2。"
            "连接时关闭 Thonny、视觉上位机等占用串口的软件。"
        ))

        job_panel = QFrame(objectName="supportPanel")
        job_layout = QVBoxLayout(job_panel)
        layout.addWidget(job_panel)
        job_row = QHBoxLayout()
        self.job_info = label("", "supportCardTitle")
        job_row.addWidget(self.job_info, 1)
        self.load_saved_button = QPushButton("载入上次保存")
        self.load_saved_button.setToolTip("仅载入最新一次保存的结果。请核对工件 SN；载入不会转动电机。")
        self.load_saved_button.clicked.connect(self.load_saved_requested)
        job_row.addWidget(self.load_saved_button)
        job_layout.addLayout(job_row)
        planes = QGridLayout()
        job_layout.addLayout(planes)
        for column, title in enumerate((
            "校正面", "锁存去重建议（从 A 端顺时针）", "该面刀位角（从 A 端顺时针）", "操作",
        )):
            planes.addWidget(label(title, "supportCardTitle"), 0, column)
        self.sides = {}
        self.offsets = {}
        self.position_buttons = {}
        for row, (side, title, button_text) in enumerate(self.PLANES, 1):
            self.sides[side] = label("--", "supportCardTitle")
            offset = QDoubleSpinBox()
            offset.setDecimals(1)
            offset.setRange(-0.1, 359.9)
            offset.setSpecialValueText("待实测")
            offset.setSuffix("°")
            offset.setValue(-0.1)
            offset.setKeyboardTracking(False)
            offset.setToolTip(
                "以白线对准本工位的零位姿态为基准，从 A 端顺时针量到该面刀位。"
            )
            offset.valueChanged.connect(self._tool_changed)
            self.offsets[side] = offset
            position = QPushButton(button_text, objectName="startButton")
            position.clicked.connect(lambda _checked=False, selected=side: self._confirm_motion(selected))
            self.position_buttons[side] = position
            planes.addWidget(label(title), row, 0)
            planes.addWidget(self.sides[side], row, 1)
            planes.addWidget(offset, row, 2)
            planes.addWidget(position, row, 3)
        planes.setColumnStretch(1, 2)
        planes.setColumnStretch(2, 1)
        top_row = QHBoxLayout()
        self.top_zero = QPushButton("两面刀位设为 0°")
        top_row.addWidget(self.top_zero)
        top_row.addWidget(label(
            "两面刀位都与白线基准同方位时可用；这里只设刀位，不记转子当前位置。"
            "换工装须重核。"
        ), 1)
        job_layout.addLayout(top_row)
        self.manual_reference = label()
        job_layout.addWidget(self.manual_reference)

        motion_panel = QFrame(objectName="supportPanel")
        motion_layout = QVBoxLayout(motion_panel)
        layout.addWidget(motion_panel)
        row = QHBoxLayout()
        row.addWidget(label("定位状态", "supportCardTitle"))
        row.addStretch()
        self.set_zero = QPushButton("手动设零 0°")
        self.set_zero.setToolTip("白线对准该工位的基准后点击；不会发步进脉冲。一次只用于定位一面。")
        self.jog_button = QPushButton("空载方向点动")
        self.stop_motion = QPushButton("停止定位  Del", objectName="stopButton")
        row.addWidget(self.set_zero)
        row.addWidget(self.jog_button)
        row.addWidget(self.stop_motion)
        motion_layout.addLayout(row)
        self.preview = label()
        self.motion_status = label("", "supportCardTitle")
        motion_layout.addWidget(self.preview)
        motion_layout.addWidget(self.motion_status)
        layout.addWidget(label(
            "只用于与高速测量工位机械分开的步进台。本页不控制刀具，也不测量机械角度；"
            "定位后断开动力并机械锁紧，再核对、去重及复测。停止定位按钮不能代替硬件断电。"
        ))
        layout.addStretch()

        self.refresh_button.clicked.connect(self.refresh_ports)
        self.connect_button.clicked.connect(self._toggle_port)
        self.top_zero.clicked.connect(self._set_top_zero)
        self.set_zero.clicked.connect(self._set_manual_zero)
        self.jog_button.clicked.connect(self._confirm_jog)
        self.stop_motion.clicked.connect(self.driver.stop)
        self.driver.changed.connect(self._update)
        self._update()

    def refresh_ports(self):
        old = self.port.currentData()
        self.port.clear()
        for name, description in self.driver.ports():
            self.port.addItem(f"{name} · {description}" if description else name, name)
        previous = self.port.findData(old)
        if previous >= 0:
            self.port.setCurrentIndex(previous)
        self._update()

    def _toggle_port(self):
        if self.driver.connected:
            if not self.driver.locked:
                self.driver.disconnect_port()
        else:
            self.driver.connect_port(self.port.currentData())

    def set_measurement_busy(self, busy):
        self.measurement_busy = busy
        if busy:
            self.driver.clear_manual_zero()
        self._update()

    def set_saved_job_available(self, available):
        self._saved_job_available = available
        self._update()

    def set_job(self, job, *, restored=False):
        if job is None and self.job is not None and self.driver.locked:
            self.driver.stop()
        self.driver.clear_manual_zero()
        self.job = job
        self._restored_job = restored
        self._last_motion = None
        self._last_jog = False
        if job is not None:
            key = (job.model, job.rotation)
            if key != self._fixture_key:
                for offset in self.offsets.values():
                    offset.setValue(-0.1)
            self._fixture_key = key
        self._update()

    def _target(self, side):
        if self.job is None or side not in self.sides:
            return None
        plane = getattr(self.job, side)
        tool = self.offsets[side].value()
        if plane.angle_cw is None or tool < 0:
            return None
        return shortest_travel_from_zero(plane.angle_cw, tool)

    def _can_set_zero(self):
        return (
            self.job is not None and not self.measurement_busy and self.driver.ready
            and self.driver.manual_supported and not self.driver.manual_zero_pending
        )

    def _tool_changed(self, *_args):
        self.driver.clear_manual_zero()
        self._update()

    def _set_top_zero(self):
        if self.job is None or self.measurement_busy or self.driver.locked:
            return
        for offset in self.offsets.values():
            offset.setValue(0.0)

    def _set_manual_zero(self):
        if self._can_set_zero():
            self._last_motion = None
            self.driver.set_manual_zero()

    def _confirm_jog(self):
        if self.measurement_busy or not self.driver.jog_ready:
            return
        board = self.driver.board
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("确认空载点动")
        box.setTextFormat(Qt.PlainText)
        box.setText("固定低速点动一小段，用来观察从 A 端看的方向。")
        box.setInformativeText(
            "请确认转子和负载已脱开、电机固定、手和工具已离开轴端，步进台可独立断动力。"
            "程序不会自动重试，也不会改写方向参数。"
        )
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        box.button(QMessageBox.Yes).setText("确认空载，点动一次")
        box.button(QMessageBox.No).setText("取消")
        if (
            box.exec() == QMessageBox.Yes and self.driver.board == board and not self.measurement_busy
            and self.driver.jog_for_direction()
        ):
            self._last_motion = None
            self._last_jog = True
            self._update()

    def _confirm_motion(self, side):
        target = self._target(side)
        zero_id = self.driver.manual_zero_id
        if self.measurement_busy or zero_id is None or target is None:
            self._update()
            return
        travel, rotation = target
        job = self.job
        title = next(title for key, title, _button in self.PLANES if key == side)
        selected = getattr(job, side)
        extrapolated = selected.extrapolation_multiple is not None
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("确认低速定位")
        box.setTextFormat(Qt.PlainText)
        direction = DIRECTIONS[rotation]
        box.setText(f"工件 {job.sn}｜{title}｜从手动零位{direction}转 {travel:.1f}°（从 A 端看）")
        instructions = (
            "请确认是同一工件，装夹牢固、设零后转子未被移动、刀具和手已离开旋转范围。"
            "该操作不启动加工。"
        )
        if extrapolated:
            instructions += (
                f"\n\n该面为外推：去重建议 {selected.mass_mg:.3f} mg、"
                f"{selected.angle_cw:.1f}°（从 A 端顺时针），"
                f"不平衡量为该面试重的 {selected.extrapolation_multiple:.1f} 倍。"
                "请核对建议值，去重后复测。"
            )
        box.setInformativeText(instructions)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        box.button(QMessageBox.Yes).setText("已核对，继续定位" if extrapolated else "确认定位")
        box.button(QMessageBox.No).setText("取消")
        if (
            box.exec() == QMessageBox.Yes and self.job is job and not self.measurement_busy
            and self.driver.manual_zero_id == zero_id and self._target(side) == target
        ):
            if self.driver.move(travel, rotation, relative=True):
                self._last_motion = (title, direction)
                self._update()

    def _update(self, *_args):
        status = self.driver.status
        connected, locked = self.driver.connected, self.driver.locked
        jog_state = status.get("jog", "off")
        jog_mode = jog_state != "off"
        if not jog_mode:
            self._last_jog = False
        self.jog_button.setEnabled(not self.measurement_busy and self.driver.jog_ready)
        self.jog_button.setToolTip({
            "verify_permit": "核验本工位真实 IN1 许可的断开、闭合。本次连接尚未观察到断开；不可短接。",
            "permit_open": "IN1 定位台许可未闭合。",
            "ready": "不装转子，点动一次；观察从 A 端看的转向。",
        }.get(jog_state, "需新版固件进入空载点动模式。只读或正常 A/B 定位时不启用。"))
        self.port.setEnabled(not connected)
        self.refresh_button.setEnabled(not connected)
        self.connect_button.setText("断开" if connected else "连接")
        self.connect_button.setEnabled(not locked if connected else self.port.count() > 0)
        self.stop_motion.setEnabled(
            connected and self.driver.board is not None and locked and not self.driver.stopping
        )
        editable = self.job is not None and not locked and not self.measurement_busy
        self.top_zero.setEnabled(editable)
        for offset in self.offsets.values():
            offset.setEnabled(editable)

        self.load_saved_button.setEnabled(
            self._saved_job_available and self.job is None and not locked and not self.measurement_busy
        )
        if self.job is None:
            self.job_info.setText("等待测量交接，或载入上次保存的去重结果。")
        else:
            source = "上次保存（请核对 SN）" if self._restored_job else "本次测量"
            self.job_info.setText(
                f"{source}：{self.job.sn}  |  型号：{self.job.model}  |  测量 {self.job.rpm:.0f} RPM"
            )
        for side, field in self.sides.items():
            plane = getattr(self.job, side) if self.job is not None else None
            extrapolated = plane is not None and plane.extrapolation_multiple is not None
            style = "color: #b45309;" if extrapolated else ""
            if field.styleSheet() != style:
                field.setStyleSheet(style)
            if plane is None:
                field.setText("--")
                continue
            angle = f"{plane.angle_cw:.1f}°" if plane.angle_cw is not None else "无可定位角"
            warning = (
                f" · 外推（试重不平衡量的 {plane.extrapolation_multiple:.1f} 倍）" if extrapolated else ""
            )
            field.setText(f"{plane.mass_mg:.3f} mg · {angle}{warning}")
        if status:
            firmware = (
                "仅空载方向点动，A/B 定位禁用" if jog_mode else
                "不支持手动设零，需更新定位固件" if not self.driver.manual_supported else
                "已配置手动定位" if status["configured"] else "只读或步进参数未配置"
            )
            self.signals.setText(
                f"ESP32 {self.driver.board}  |  "
                f"IN1 定位台许可：{'闭合' if status['permit'] else '未闭合'}  |  固件：{firmware}"
            )
        else:
            self.signals.setText(
                self.driver.message if self.port.count() or connected or locked else
                "未发现可用串口。检查 USB 数据线和驱动，在系统中看到 COM / cu.usbserial 后点刷新。"
            )

        can_move = editable and self.driver.manual_zero_id is not None
        targets = {side: self._target(side) for side in self.sides}
        self.manual_reference.setVisible(editable)
        if editable:
            turns = []
            for side, plane, _button in self.PLANES:
                if targets[side] is not None:
                    travel, rotation = targets[side]
                    turns.append(f"{plane}：{DIRECTIONS[rotation]}转 {travel:.1f}°")
            self.manual_reference.setText(
                f"从手动零位的转角预览（从 A 端看）：{'；'.join(turns)}。A、B 两面分别以同一白线为基准，不累计。"
                if turns else "转角预览：填写实测刀位角后显示各面从手动零位起的转角。"
            )
        self.set_zero.setEnabled(self._can_set_zero())
        for side, button in self.position_buttons.items():
            target = targets[side]
            button.setEnabled(can_move and target is not None)
            if target is not None:
                travel, rotation = target
                tool = self.offsets[side].value()
                station = "刀位 0°（白线基准）" if tool == 0.0 else f"刀位 {tool:.1f}°"
                button.setToolTip(f"从手动零位{DIRECTIONS[rotation]}转 {travel:.1f}°，将去重点送到{station}。")
            else:
                button.setToolTip("本面需有有效去重角，并填写实测刀位角。")
        if self.measurement_busy:
            preview = "采集尚未停止，不能定位。"
        elif locked:
            preview = "等待当前运动结束或确认停止。"
        elif jog_mode:
            preview = {
                "verify_permit": "空载点动未就绪：核验 IN1 的断开、闭合，不可短接。",
                "permit_open": "空载点动未就绪：定位台许可未闭合。",
                "ready": "空载方向点动就绪，不需要测量结果；拆下转子后试转一次。",
            }[jog_state]
        elif self.job is None:
            preview = "等待去重结果。载入或接收结果不会启动电机。"
        elif not status:
            preview = "等待 ESP32 连接并返回状态。"
        elif not self.driver.manual_supported:
            preview = "当前固件不支持手动设零；更新 ESP32 的定位程序后再连接。"
        elif not (status.get("configured") and status.get("permit")):
            blockers = []
            if not status.get("configured"):
                blockers.append("固件处于只读状态或步进参数未配置")
            if not status.get("permit"):
                blockers.append("硬件定位许可未闭合")
            preview = "不能定位：" + "、".join(blockers) + "。"
        elif not self.driver.ready:
            preview = "等待 ESP32 状态更新。"
        elif not any(target is not None for target in targets.values()):
            preview = "请填写有去重角的校正面的实测刀位角。"
        elif self.driver.manual_zero_pending:
            preview = "等待 ESP32 确认手动零位；此操作不转电机。"
        elif not can_move:
            preview = "将白线对准本工位的基准，再点「手动设零」。"
        else:
            preview = "已记录手动零位，选择 A 或 B 面定位一次。设零后不要再挪动转子。"
        self.preview.setText(preview)
        state = status.get("state")
        if locked and not connected:
            text = "定位停止未确认；先用现场硬件停机，重连同一块 ESP32 后才可恢复测量。"
        elif locked and self.driver.stopping:
            text = self.driver.message
        elif state in ("index", "settle") and self._last_jog:
            text = "空载点动中…" if state == "index" else "点动步数已到，等待撤销驱动请求…"
        elif state in ("home", "verify", "index", "settle"):
            text = {"home": "正在寻找光电零位…", "verify": "正在校验两次零位间的步数…",
                    "index": "正在转向所选去重点…", "settle": "步数已到，等待撤销驱动请求…"}[state]
        elif state == "done" and not locked and self._last_jog:
            text = (
                f"空载点动完成（步数估算 {status['angle']:.1f}°），已撤销驱动请求。"
                "从 A 端看，若观察到顺时针，方向参数记 0；逆时针记 1。未观察到转动则不填写。"
            )
        elif state == "done" and not locked and self._last_motion:
            title, direction = self._last_motion
            text = (
                f"{title}步数定位完成（估算{direction} {status['angle']:.1f}°）。"
                "已撤销驱动请求；请核对位置，换面需重新设零。"
            )
        elif state == "stopped" and not locked:
            text = "ESP32 已撤销驱动请求；不代表机械已停稳。"
        elif state == "fault" and not locked:
            text = "定位中止 · " + FAULTS.get(status.get("reason"), "请检查定位硬件。")
        else:
            text = self.driver.message
        self.motion_status.setText(text)
