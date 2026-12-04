"""Event-driven USB serial client. Never starts or retries a move on reconnect."""

import json
import time
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QIODevice, QObject, QTimer, Signal
from PySide6.QtSerialPort import QSerialPort, QSerialPortInfo


# Reject older firmware with the H5 / active-high STEP pinout.
PROTOCOL = "DBINDEX2"
ACTIVE = ("home", "verify", "index", "settle")
TERMINAL = ("done", "stopped", "fault")
HANDSHAKE_SECONDS = 5.0
PORT_SETTLE_SECONDS = 0.6
ZERO_REPLY_SECONDS = 0.8


class Esp32Indexer(QObject):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._port = QSerialPort(self)
        self._port.setBaudRate(115200)
        self._port.setDataBits(QSerialPort.DataBits.Data8)
        self._port.setParity(QSerialPort.Parity.NoParity)
        self._port.setStopBits(QSerialPort.StopBits.OneStop)
        self._port.setFlowControl(QSerialPort.FlowControl.NoFlowControl)
        self._port.readyRead.connect(self._receive)
        self._port.errorOccurred.connect(self._port_error)
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._poll)
        self._rx = bytearray()
        self._session = None
        self.board = None
        self._lock_board = None
        self._move_id = None
        self._next_id = 1
        self._next_zero_id = 1
        self._requested_zero = None
        self._zero_confirmed = False
        self._zero_sent_at = 0.0
        self._stop_token = None
        self._last_reply = 0.0
        self._move_sent_at = 0.0
        self._hello_after = 0.0
        self._handshake_hint = ""
        self.status = {}
        self.message = "未连接 ESP32"

    @staticmethod
    def ports():
        candidates = {}
        for port in QSerialPortInfo.availablePorts():
            location = port.systemLocation()
            name = location if location.startswith("/dev/") else port.portName()
            if name.startswith("/dev/tty."):
                callout = "/dev/cu." + name[len("/dev/tty."):]
                if Path(callout).exists():
                    name = callout
            description = port.description() or port.manufacturer() or ""
            identity = f"{name} {description}".lower()
            ch340 = (port.hasVendorIdentifier() and port.vendorIdentifier() == 0x1A86) or any(
                key in identity for key in ("ch340", "ch341", "wch")
            )
            usb = any(key in identity for key in ("usb", "ch340", "ch341", "wch", "silicon labs"))
            priority = 0 if ch340 else 1 if usb else 2
            if name not in candidates or priority < candidates[name][0]:
                candidates[name] = priority, description
        return [
            (name, details[1])
            for name, details in sorted(candidates.items(), key=lambda entry: (entry[1][0], entry[0]))
        ]

    @property
    def connected(self):
        return self._session is not None

    @property
    def locked(self):
        """A motion request exists without a verified terminal reply."""
        return self._lock_board is not None

    @property
    def stopping(self):
        return self._stop_token is not None

    @property
    def _motion_link_ready(self):
        return (
            self.connected and not self.locked and self.board is not None
            and self.status.get("permit") is True
            and self.status.get("state") not in ACTIVE
            and time.monotonic() - self._last_reply < 0.6
        )

    @property
    def ready(self):
        return self._motion_link_ready and self.status.get("configured") is True

    @property
    def jog_ready(self):
        return self._motion_link_ready and self.manual_supported and self.status.get("jog") == "ready"

    @property
    def manual_supported(self):
        return self.status.get("reference_mode") == "manual"

    @property
    def manual_zero_pending(self):
        return self._requested_zero is not None and not self._zero_confirmed

    @property
    def manual_zero_id(self):
        if self.ready and self.manual_supported and self._zero_confirmed and self.status.get("state") == "idle":
            return self._requested_zero
        return None

    def clear_manual_zero(self):
        self._requested_zero = None
        self._zero_confirmed = False

    def set_manual_zero(self):
        if not self.ready or not self.manual_supported or self.status.get("state") in ACTIVE:
            return False
        self._requested_zero = zero_id = self._next_zero_id
        self._next_zero_id += 1
        self._zero_confirmed = False
        self._zero_sent_at = time.monotonic()
        sent = self._send("set_zero", zero=zero_id)
        if not sent:
            self.clear_manual_zero()
        self.changed.emit()
        return sent

    def connect_port(self, name):
        if not name or self.connected:
            return
        try:
            self._port.setPortName(name)
            if not self._port.open(QIODevice.OpenModeFlag.ReadWrite):
                self._open_failed(name, self._port.errorString())
                return
            # Do not deliberately pulse the board's boot/reset control lines.
            self._port.setDataTerminalReady(False)
            self._port.setRequestToSend(False)
            if not self._port.isOpen() or self._port.error() == QSerialPort.SerialPortError.ResourceError:
                self._open_failed(name, self._port.errorString())
                return
        except (OSError, RuntimeError) as exc:
            self._open_failed(name, str(exc))
            return
        self._rx.clear()
        self._session = uuid4().hex
        self.board = None
        self.status = {}
        self._next_id = 1
        self._next_zero_id = 1
        self.clear_manual_zero()
        self._last_reply = time.monotonic()
        self._hello_after = self._last_reply + PORT_SETTLE_SECONDS
        self._handshake_hint = ""
        self.message = f"{name} 已打开 · 等待 ESP32 定位固件握手…"
        self._timer.start()
        self.changed.emit()

    def _open_failed(self, name, detail):
        busy = "busy" in detail.lower() or "locking" in detail.lower() or "占用" in detail
        if busy:
            hint = "串口可能被占用，请退出 Thonny 或其他上位机实例，释放串口后再点连接。"
        else:
            hint = "请检查端口、权限，以及 Thonny 或其他程序是否占用串口。"
        self.disconnect_port(f"无法打开 {name}：{detail}。{hint}")

    def disconnect_port(self, message="已断开 ESP32，串口已释放"):
        self._timer.stop()
        # Preserve _lock_board across link loss. Only a fresh handshake with
        # the same board may clear an unconfirmed move.
        self._session = self.board = self._move_id = None
        self._stop_token = None
        self.clear_manual_zero()
        self._rx.clear()
        self.status = {}
        self.message = message
        if self._port.isOpen():
            self._port.close()
        self.changed.emit()

    def shutdown(self):
        if not self.connected and not self._port.isOpen():
            self._timer.stop()
            return
        try:
            if self.connected and self.locked:
                self.stop()
                if self._port.isOpen():
                    self._port.flush()  # Best effort; the firmware also expires the heartbeat.
        finally:
            self.disconnect_port()

    def move(self, angle, direction, *, relative=False):
        if not self.ready or direction not in ("cw", "ccw") or not (
            type(angle) in (int, float) and 0 <= angle < 360
        ) or relative != self.manual_supported:
            return False
        zero_id = self.manual_zero_id
        if relative and (zero_id is None or angle > 180):
            return False
        if relative:
            return self._submit_move("move_relative", angle=angle, direction=direction, zero=zero_id)
        return self._submit_move("move", angle=angle, direction=direction)

    def jog_for_direction(self):
        return self.jog_ready and self._submit_move("jog_test")

    def _submit_move(self, op, **fields):
        self.clear_manual_zero()
        self._lock_board = self.board
        self._move_id = self._next_id
        self._next_id += 1
        self._stop_token = None
        self._move_sent_at = time.monotonic()
        self.message = "方向点动已提交，等待板端确认…" if op == "jog_test" else "定位指令已提交，等待板端确认…"
        sent = self._send(op, id=self._move_id, **fields)
        self.changed.emit()
        return sent

    def stop(self):
        if not self.connected or self.board is None or self.stopping:
            return
        self.clear_manual_zero()
        self._stop_token = uuid4().hex
        self._lock_board = self.board
        self.message = "正在请求停止定位，等待 ESP32 确认…"
        self._send("stop", stop=self._stop_token)
        self.changed.emit()

    def _send(self, op, **fields):
        if not self.connected:
            return False
        data = (json.dumps({"v": PROTOCOL, "session": self._session, "op": op, **fields}) + "\n").encode()
        if self._port.bytesToWrite() > 512:
            self.disconnect_port("串口发送积压，已释放串口，请重新连接。")
            return False
        count = self._port.write(data)
        if self.connected and count != len(data):
            self.disconnect_port("串口写入失败：" + self._port.errorString())
            return False
        return self.connected

    def _port_error(self, error):
        if self.connected and error != QSerialPort.SerialPortError.NoError:
            self.disconnect_port("串口异常：" + self._port.errorString())

    def _poll(self):
        now = time.monotonic()
        if self._requested_zero is not None and (
            now - self._last_reply >= 0.6
            or (self.manual_zero_pending and now - self._zero_sent_at >= ZERO_REPLY_SECONDS)
        ):
            self.clear_manual_zero()
        if now - self._last_reply > (HANDSHAKE_SECONDS if self.board is None else 1.2):
            if self.board is None:
                detail = self._handshake_hint or (
                    "无设备应答。板载 USB-C 请用 SERIAL_TRANSPORT=usb；外接 3.3 V H2 请用 h2。"
                )
                self.disconnect_port("串口已打开，但 ESP32 握手失败：" + detail)
            else:
                self.disconnect_port("ESP32 心跳中断，串口已释放；确认设备状态后可重新连接。")
        elif self.board is None and now < self._hello_after:
            return
        elif self.stopping:
            # Stop retries are idempotent. Never send motion heartbeats while
            # awaiting STOP, so a lost STOP frame still expires at the device.
            self._send("stop", stop=self._stop_token)
        elif (
            self._move_id is not None and self.status.get("id") != self._move_id
            and now - self._move_sent_at > 0.8
        ):
            self.stop()
        else:
            self._send("hello" if self.board is None else "ping")
            self.changed.emit()

    def _receive(self):
        data = bytes(self._port.readAll())
        if not self.connected or not data:
            return
        self._rx.extend(data)
        while b"\n" in self._rx and self.connected:
            line, _, self._rx = self._rx.partition(b"\n")
            if len(line) > 512:
                self.disconnect_port("收到超长串口帧")
                return
            try:
                status = json.loads(line)
            except (ValueError, UnicodeError):
                if self.board is not None and line.strip().startswith(b"DBINDEX2 READY "):
                    self.disconnect_port("检测到 ESP32 已重启，串口已释放；确认设备状态后可重新连接。")
                    return
                if line.lstrip().startswith(b">>>"):
                    self._release_console()
                    return
                if self.board is None:
                    self._observe_startup(line.strip())
                continue
            self._accept(status)
        # A friendly REPL prompt is not necessarily newline-terminated.
        if self.connected and self._rx.lstrip().startswith(b">>>"):
            self._release_console()
            return
        if self.connected and len(self._rx) > 512:
            self.disconnect_port("收到无效串口帧")

    def _release_console(self):
        self.disconnect_port("ESP32 已进入 MicroPython 控制台，串口已释放，可在 Thonny 中维护。")

    def _observe_startup(self, line):
        if line.startswith(b"DBINDEX2 READY"):
            self._handshake_hint = "定位固件已启动，但未收到握手回复。请核对所选串口及串口双向通信。"
        elif line.startswith((b"DM542 vision platform", b"ERR UNKNOWN_COMMAND")):
            self._handshake_hint = "检测到视觉或旧版固件，请写入本项目的 ESP32 定位固件。"
        elif line.startswith((b">>>", b"MicroPython", b"Traceback")):
            self._handshake_hint = "串口有 MicroPython 控制台输出，定位程序未正常运行。检查三个固件文件并复位。"
        elif line and not self._handshake_hint:
            self._handshake_hint = "串口有数据，但没有定位固件回复。请核对端口及 115200、8N1。"

    def _accept(self, status):
        if (
            self.connected and self.board is None and isinstance(status, dict)
            and status.get("v") == "DBINDEX1"
        ):
            self._handshake_hint = "检测到旧版 DBINDEX1 固件，请更新为本项目的 DBINDEX2。"
        if not self.connected or not isinstance(status, dict) or (
            status.get("v") != PROTOCOL or status.get("session") != self._session
        ):
            return
        board, state, command_id = status.get("board"), status.get("state"), status.get("id")
        angle = status.get("angle")
        reference_mode, zero_id = status.get("reference_mode"), status.get("zero")
        jog = status.get("jog", "off")  # Backward-compatible: an older board never enables the button.
        if (
            not isinstance(board, str) or len(board) != 12
            or any(c not in "0123456789abcdef" for c in board)
            or state not in ("idle", *ACTIVE, *TERMINAL)
            or type(command_id) is not int or command_id < 0
            or type(angle) not in (int, float) or not 0 <= angle < 360
            or not isinstance(status.get("reason"), str)
            or any(type(status.get(key)) is not bool for key in ("permit", "optical", "configured"))
            or reference_mode not in (None, "optical", "manual")
            or jog not in ("off", "verify_permit", "permit_open", "ready")
            or (jog != "off" and (reference_mode != "manual" or status["configured"] or zero_id is not None))
            or (reference_mode == "manual" and "zero" not in status)
            or (zero_id is not None and (
                reference_mode != "manual" or state != "idle"
                or type(zero_id) is not int or not 1 <= zero_id <= 0x7fffffff
            ))
        ):
            self.disconnect_port("ESP32 返回了无法验证的状态")
            return
        if self.board is None:
            if (state, command_id) != ("idle", 0):
                return
            if self.locked and self._lock_board != board:
                self.disconnect_port("不是上次定位的 ESP32，无法确认旧板状态")
                return
            self.board = board
            self._lock_board = None
        elif self.board != board:
            self.disconnect_port("ESP32 板号变化，请重新连接")
            return
        if state in ACTIVE and self._move_id != command_id:
            self._lock_board = board
            self.stop()
            if not self.connected:
                return
        elif (
            self.locked and self._lock_board == board
            and ((state == "stopped" and self.stopping and status.get("stop") == self._stop_token)
                 or (state in TERMINAL and self._move_id == command_id))
        ):
            self._lock_board = self._move_id = None
            self._stop_token = None
        now = time.monotonic()
        if self._requested_zero is not None:
            if (
                reference_mode != "manual" or not status["permit"] or not status["configured"]
                or now - self._last_reply >= 0.6
                or (self.manual_zero_pending and now - self._zero_sent_at >= ZERO_REPLY_SECONDS)
                or (self._zero_confirmed and zero_id != self._requested_zero)
            ):
                self.clear_manual_zero()
            elif zero_id == self._requested_zero:
                self._zero_confirmed = True
        self._last_reply = now
        self.status = status
        if not self.locked:
            self.message = "ESP32 已连接"
        self.changed.emit()
