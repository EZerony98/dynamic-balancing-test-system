"""Install these three .py files at the root of the ESP32 MicroPython filesystem."""

import json
from binascii import hexlify
from machine import Pin, UART, WDT, unique_id
from time import sleep_ms, sleep_us, ticks_add, ticks_diff, ticks_ms

# H5-5 is a drive request, not a safety output. The hardware gate must
# keep the driver disabled during boot/reset, independent of the ESP32.
DRIVE_REQUEST = Pin(23, Pin.OUT, value=0)
# Through the board's 5 V translator: CN11-1 (E_PWM2) and CN10-2 (E_PWM1).
# Common anode: the driver input is asserted when its negative terminal is low.
STEP_IDLE = 1
STEP_ACTIVE = 0
STEP = Pin(12, Pin.OUT, value=STEP_IDLE)
DIR = Pin(14, Pin.OUT, value=0)
# CN9-2 is the independent positioning station's drive permissive.
PERMIT = Pin(39, Pin.IN)

from controller import ACTIVE, Indexer
import settings


RX_BURST_BYTES = 128
USB_READ_BUDGET_MS = 4
FRAME_GAP_MS = 350
MAINTENANCE_WINDOW_MS = 2000


class BoardIO:
    def __init__(self):
        self._photo = None

    def permit(self):
        return PERMIT.value() == 0

    def optical_active(self):
        # Leave CN9-1 untouched in manual mode. Only the legacy optical
        # reference path requests this input.
        if self._photo is None:
            self._photo = Pin(36, Pin.IN)
        return self._photo.value() == 0

    def request_drive(self, enabled):
        if enabled and self.permit():
            STEP.value(STEP_IDLE)
            DRIVE_REQUEST.value(1)
        else:
            DRIVE_REQUEST.value(0)
            STEP.value(STEP_IDLE)

    def set_direction(self, level):
        DIR.value(level)

    def pulse_step(self):
        if not self.permit() or not DRIVE_REQUEST.value():
            return False
        STEP.value(STEP_ACTIVE)
        try:
            sleep_us(20)
        finally:
            STEP.value(STEP_IDLE)
        return self.permit()


class UsbConsole:
    """CH340C connects to the running MicroPython console, not to UART2."""

    def __init__(self):
        import sys
        try:
            import select
        except ImportError:
            import uselect as select

        self._input, self._output = sys.stdin, sys.stdout
        self._poller, self._readable = select.poll(), select.POLLIN
        self._faults = getattr(select, "POLLERR", 0) | getattr(select, "POLLHUP", 0)
        self._byte = bytearray(1)
        self._poller.register(self._input, self._readable)

    def read(self, limit):
        data = bytearray()
        deadline = ticks_add(ticks_ms(), USB_READ_BUDGET_MS)
        # In MicroPython 1.19.1, stdin.read(1) reads a *character*. A leading
        # UTF-8 byte can make it wait for more bytes despite a readable poll.
        # Poll per byte and use readinto with an exactly one-byte buffer.
        for _ in range(limit):
            if ticks_diff(ticks_ms(), deadline) >= 0:
                break
            events = self._poller.poll(0)
            if not events:
                break
            flags = events[0][1]
            if flags & self._faults:
                raise OSError("USB console poll failed")
            if not (flags & self._readable) or self._input.readinto(self._byte) != 1:
                break
            data.append(self._byte[0])
        return data

    def write(self, data):
        return self._output.write(data.decode())

    def close(self):
        # Return the console to MicroPython without closing stdin or stdout.
        self._poller.unregister(self._input)


def open_transport(name):
    if name == "usb":
        return UsbConsole()
    if name == "h2":
        return UART(2, baudrate=115200, tx=17, rx=16, timeout=0, timeout_char=0, rxbuf=1024)
    raise ValueError("SERIAL_TRANSPORT must be 'usb' or 'h2'")


def wait_for_maintenance_interrupt(serial):
    # On normal boot, allow Ctrl+C before the watchdog starts. Discard any
    # queued host traffic in this window; the host will retry HELLO.
    deadline = ticks_add(ticks_ms(), MAINTENANCE_WINDOW_MS)
    while ticks_diff(deadline, ticks_ms()) > 0:
        serial.read(RX_BURST_BYTES)
        sleep_ms(10)


def serve(serial, indexer, board, transport, watchdog):
    # Informational only: the host requires a verified hello before enabling
    # controls. Neither transport starts motion just by connecting.
    ready = ("DBINDEX2 READY " + transport + "\n").encode()
    if serial.write(ready) != len(ready):
        raise OSError("Could not write ESP32 ready banner")
    line = bytearray()
    discard = False
    fragment_at = None
    while True:
        data = serial.read(RX_BURST_BYTES)
        now = ticks_ms()
        if fragment_at is not None and ticks_diff(now, fragment_at) >= FRAME_GAP_MS:
            # Do not join a partial frame from a lost session to a later
            # connection. During a move, any such timeout withdraws drive.
            if indexer.state in ACTIVE:
                indexer.abort("serial")
            line = bytearray()
            discard = False
            fragment_at = None
        for byte in data or b"":
            if byte != 10:
                if not discard and len(line) < 240:
                    line.append(byte)
                elif not discard:
                    discard = True
                    indexer.abort("serial")
                continue
            if not discard and line:
                try:
                    message = json.loads(bytes(line).decode())
                except ValueError:
                    indexer.abort("serial")
                else:
                    if indexer.command(message, ticks_ms()):
                        data = (json.dumps(indexer.status(board)) + "\n").encode()
                        if serial.write(data) != len(data):
                            indexer.abort("serial")
            line = bytearray()
            discard = False
        if data:
            fragment_at = now if line or discard else None
        indexer.tick(ticks_ms())
        if watchdog is not None:
            watchdog.feed()
        sleep_ms(1)


def run():
    io = BoardIO()
    io.request_drive(False)
    transport = settings.SERIAL_TRANSPORT
    serial = None
    try:
        # Missing flag on older settings.py means maintenance, never motion.
        debug = getattr(settings, "DEBUG_MODE", True)
        if type(debug) is not bool:
            raise ValueError("DEBUG_MODE must be True or False")
        serial = open_transport(transport)
        if not debug:
            wait_for_maintenance_interrupt(serial)
        indexer = Indexer(
            io, ticks_add, ticks_diff,
            enabled=(not debug and settings.MOTION_ENABLED is True),
            steps_per_rev=settings.STEPS_PER_ROTOR_REV,
            cw_level=settings.DIR_LEVEL_FOR_CW, rpm=settings.INDEX_RPM,
            reference_mode=getattr(settings, "INDEX_REFERENCE", "manual"),
            commissioning_jog=(not debug and getattr(settings, "COMMISSIONING_JOG", False) is True),
        )
        watchdog = None if debug else WDT(timeout=2000)
        serve(serial, indexer, hexlify(unique_id()).decode(), transport, watchdog)
    finally:
        try:
            io.request_drive(False)
        finally:
            if serial is not None:
                if transport == "usb":
                    serial.close()
                else:
                    serial.deinit()


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        # The watchdog is never running in maintenance mode. In production a
        # Ctrl+C after startup has cleaned up drive, but cannot stop the WDT.
        pass
