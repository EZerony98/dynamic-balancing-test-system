"""Offline checks: coordinate conventions, local drive gates and UART state."""

import sys
import time
import json
import unittest
from dataclasses import replace
from io import BytesIO, StringIO
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtSerialPort import QSerialPort

from PySide6.QtWidgets import QApplication, QMessageBox

from drivers.esp32_indexer import Esp32Indexer
from firmware.esp32_indexer import controller, settings
from firmware.esp32_indexer.controller import HEARTBEAT_MS, JOG_PULSE_LIMIT, PROTOCOL, Indexer
from models.dual_plane_balance import DualPlaneCorrection, PlaneCorrection
from repositories.removal_result import RemovalResultStore
from services.rotor_indexing import removal_job, shortest_travel_from_zero, travel_from_home
from ui.pages.rotor_indexing_page import RotorIndexingPage


SESSION = "1" * 32
BOARD = "001122334455"


def make_result():
    return DualPlaneCorrection(
        9000.0, PlaneCorrection(.015, 3.0, 35),
        PlaneCorrection(0.0, 0.0, None),
    )


class RemovalCoordinatesTest(unittest.TestCase):
    def test_canonical_angle_and_tool_offset_in_both_directions(self):
        for rotation, removal in (("cw", 215), ("ccw", 145)):
            job = removal_job("SN-1", "MODEL-X", rotation, make_result())
            self.assertEqual(job.left.mass_mg, 3)
            self.assertEqual(job.left.angle_cw, removal)
            self.assertIsNone(job.right.angle_cw)
            self.assertEqual(travel_from_home(removal, 0, rotation), 145)
        self.assertEqual(travel_from_home(350, 20, "cw"), 30)
        self.assertEqual(travel_from_home(20, 350, "ccw"), 30)

    def test_manual_indexing_uses_the_shorter_direction_from_a_end(self):
        self.assertEqual(shortest_travel_from_zero(215, 0), (145, "cw"))
        self.assertEqual(shortest_travel_from_zero(75, 0), (75, "ccw"))
        self.assertEqual(shortest_travel_from_zero(350, 20), (30, "cw"))
        self.assertEqual(shortest_travel_from_zero(20, 350), (30, "ccw"))
        self.assertEqual(shortest_travel_from_zero(180, 0), (180, "cw"))
        self.assertEqual(shortest_travel_from_zero(42, 42), (0, "cw"))
        with self.assertRaises(ValueError):
            shortest_travel_from_zero(42, -0.1)

    def test_rejects_blank_identity_and_unmeasured_tool_angle(self):
        with self.assertRaises(ValueError):
            removal_job(" ", "MODEL-X", "cw", make_result())
        with self.assertRaises(ValueError):
            travel_from_home(210, -0.1, "cw")

    def test_extrapolated_measurement_transfers_mass_angle_and_warning(self):
        result = make_result()
        result = replace(result, left=replace(result.left, trial_multiple=5.1))
        job = removal_job("S1", "M1", "cw", result)
        self.assertEqual(job.left.mass_mg, 3.0)
        self.assertEqual(job.left.angle_cw, 215.0)
        self.assertEqual(job.left.extrapolation_multiple, 5.1)
        self.assertIsNone(job.right.extrapolation_multiple)


class RemovalResultStoreTest(unittest.TestCase):
    def test_handoff_round_trips_a_job_with_one_unavailable_angle(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "handoff" / "latest.json"
            job = removal_job("转子-1", "型号-A", "ccw", make_result())
            RemovalResultStore(path).save(job)
            self.assertEqual(RemovalResultStore(path).load(), job)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_save_does_not_replace_last_job_and_invalid_angle_is_rejected(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "latest.json"
            store = RemovalResultStore(path)
            job = removal_job("SN-1", "MODEL-X", "cw", make_result())
            store.save(job)
            with self.assertRaises(ValueError):
                store.save(replace(job, rpm=float("nan")))
            self.assertEqual(store.load(), job)
            self.assertEqual(list(path.parent.iterdir()), [path])
            store.save(replace(job, left=replace(job.left, angle_cw=360.0)))
            with self.assertRaisesRegex(ValueError, "质量或角度无效"):
                store.load()


class FixtureIO:
    def __init__(self, mark_spacing=120):
        self.mark_spacing = mark_spacing
        self.position = 0
        self.level = 0
        self.permitted = True
        self.requested = False
        self.pulses = 0
        self.stuck = None

    def permit(self):
        return self.permitted

    def optical_active(self):
        return self.stuck if self.stuck is not None else self.position % self.mark_spacing < 4

    def set_direction(self, level):
        self.level = level

    def request_drive(self, requested):
        self.requested = requested

    def pulse_step(self):
        if not self.permit() or not self.requested:
            return False
        self.position += 1 if self.level else -1
        self.pulses += 1
        return True


class FirmwareBoardIOTest(unittest.TestCase):
    def test_common_anode_outputs_and_permit_gate(self):
        pins, delays = {}, []

        class Pin:
            IN, OUT = range(2)

            def __init__(self, gpio, mode, value=1):
                self.level = value
                self.mode = mode
                pins[gpio] = self

            def value(self, value=None):
                if value is not None:
                    self.level = value
                return self.level

        def observe_pulse(us):
            delays.append((us, pins[12].value(), pins[23].value()))

        fake_machine = SimpleNamespace(Pin=Pin, UART=None, WDT=None, unique_id=None)
        entry = Path(settings.__file__).with_name("main.py")
        with patch.dict(sys.modules, {
            "machine": fake_machine, "controller": controller, "settings": settings,
        }), patch.multiple(
            time, create=True, sleep_ms=None, sleep_us=observe_pulse,
            ticks_ms=None, ticks_add=None, ticks_diff=None,
        ):
            firmware = run_path(str(entry), run_name="offline_indexer_test")
        io = firmware["BoardIO"]()
        self.assertEqual(set(pins), {12, 14, 23, 39})
        self.assertEqual(pins[12].value(), 1)  # E_PWM2 idle
        self.assertEqual(pins[23].value(), 0)
        io.request_drive(True)
        self.assertFalse(io.pulse_step())
        self.assertEqual(delays, [])
        self.assertFalse(io.optical_active())  # Only the optional optical path initializes IN0.
        pins[36].value(0)
        self.assertTrue(io.optical_active())
        pins[39].value(0)
        io.set_direction(1)
        self.assertEqual(pins[14].value(), 1)  # E_PWM1 direction
        io.request_drive(True)
        self.assertTrue(io.pulse_step())
        self.assertEqual(delays, [(20, 0, 1)])
        self.assertEqual(pins[12].value(), 1)
        io.request_drive(False)
        self.assertEqual(pins[23].value(), 0)
        self.assertFalse(io.pulse_step())

    def test_usb_console_reads_only_available_bytes_and_h2_stays_selectable(self):
        class Pin:
            IN, OUT = range(2)

            def __init__(self, *_args, **_kwargs):
                pass

        class Poll:
            def register(self, stream, event):
                self.stream, self.event = stream, event

            def unregister(self, stream):
                if stream is not self.stream:
                    raise AssertionError("console must unregister its own stream")
                self.stream = None

            def poll(self, timeout):
                if timeout != 0:
                    raise AssertionError("console read must not block")
                return [(self.stream, self.event)] if self.stream.tell() < len(payload) else []

        class ConsoleInput(BytesIO):
            def read(self, *_args):
                raise AssertionError("must not use character reads")

            def readinto(self, buf):
                if len(buf) != 1:
                    raise AssertionError("read only one polled byte")
                return super().readinto(buf)

        payload = (json.dumps({"v": PROTOCOL, "op": "hello", "session": SESSION}) + "\n").encode() + b"\xe4"
        stdin, stdout = ConsoleInput(payload), StringIO()
        fake_machine = SimpleNamespace(Pin=Pin, UART=None, WDT=None, unique_id=None)
        entry = Path(settings.__file__).with_name("main.py")
        with patch.dict(sys.modules, {
            "machine": fake_machine, "controller": controller, "settings": settings,
            "select": SimpleNamespace(poll=Poll, POLLIN=1),
        }), patch.multiple(
            time, create=True, sleep_ms=None, sleep_us=None, ticks_ms=lambda: 0,
            ticks_add=lambda a, b: a + b, ticks_diff=lambda a, b: a - b,
        ):
            firmware = run_path(str(entry), run_name="offline_usb_indexer_test")
            with patch.multiple(sys, stdin=stdin, stdout=stdout):
                transport = firmware["open_transport"]("usb")
                data = transport.read(8) + transport.read(128)
                self.assertEqual(data, payload)
                self.assertEqual(transport.read(128), b"")
                self.assertEqual(transport.write(b"DBINDEX2 READY usb\n"), 19)
                transport.close()
                self.assertIsNone(transport._poller.stream)
                self.assertFalse(stdin.closed)
        self.assertEqual(stdout.getvalue(), "DBINDEX2 READY usb\n")
        with patch.dict(firmware["open_transport"].__globals__, {"UART": lambda *args, **kv: (args, kv)}):
            args, config = firmware["open_transport"]("h2")
            self.assertEqual((args, config["tx"], config["rx"], config["baudrate"]), ((2,), 17, 16, 115200))


class FirmwareRuntimeTest(unittest.TestCase):
    @staticmethod
    def frame(op, session=SESSION, **fields):
        return (json.dumps({"v": PROTOCOL, "session": session, "op": op, **fields}) + "\n").encode()

    def run_firmware(self, schedule, *, debug, transport="usb", reference="optical", commissioning=False):
        config = SimpleNamespace(
            DEBUG_MODE=debug, MOTION_ENABLED=True, SERIAL_TRANSPORT=transport, INDEX_REFERENCE=reference,
            COMMISSIONING_JOG=commissioning,
            STEPS_PER_ROTOR_REV=120, DIR_LEVEL_FOR_CW=1, INDEX_RPM=1.0,
        )
        now, output, watchdog_events = [0], [], []
        schedule = iter(schedule)
        upcoming = [next(schedule, None)]
        io = FixtureIO()
        serial = Mock()

        def read(_limit):
            if upcoming[0] is None:
                raise KeyboardInterrupt()
            available_at, data = upcoming[0]
            if now[0] < available_at:
                return b""
            upcoming[0] = next(schedule, None)
            if isinstance(data, BaseException):
                raise data
            return data

        def write(data):
            output.append(data)
            return len(data)

        def sleep(ms):
            now[0] += ms

        def watchdog(*, timeout):
            watchdog_events.append(("start", now[0], timeout))
            return SimpleNamespace(feed=lambda: watchdog_events.append(("feed", now[0])))

        serial.read.side_effect = read
        serial.write.side_effect = write
        fake_machine = SimpleNamespace(
            Pin=Mock(IN=0, OUT=1), UART=None, WDT=watchdog, unique_id=lambda: bytes.fromhex(BOARD),
        )
        with patch.dict(sys.modules, {
            "machine": fake_machine, "controller": controller, "settings": config,
        }), patch.multiple(
            time, create=True, sleep_ms=sleep, sleep_us=None, ticks_ms=lambda: now[0],
            ticks_add=lambda a, b: a + b, ticks_diff=lambda a, b: a - b,
        ):
            firmware = run_path(str(Path(settings.__file__).with_name("main.py")), run_name="offline_runtime")
        run = firmware["run"]
        with patch.dict(run.__globals__, {"BoardIO": lambda: io, "open_transport": lambda _name: serial}):
            try:
                run()
            except (KeyboardInterrupt, OSError) as exc:
                return exc, serial, io, output, watchdog_events
        self.fail("firmware unexpectedly returned without the scripted interrupt or I/O error")

    def test_debug_stays_read_only_and_releases_console_on_keyboard_interrupt(self):
        exc, serial, io, output, wdt = self.run_firmware([
            (0, self.frame("hello")), (1, self.frame("move", id=1, angle=45, direction="cw")),
            (2, KeyboardInterrupt()),
        ], debug=True)
        self.assertIsInstance(exc, KeyboardInterrupt)
        self.assertEqual(wdt, [])
        self.assertEqual(output[0], b"DBINDEX2 READY usb\n")
        self.assertFalse(json.loads(output[1])["configured"])
        self.assertEqual(json.loads(output[2])["reason"], "not_configured")
        self.assertFalse(io.requested)
        self.assertEqual(io.pulses, 0)
        serial.close.assert_called_once()

    def test_production_reset_has_a_pre_watchdog_maintenance_window(self):
        exc, serial, io, output, wdt = self.run_firmware([
            (0, self.frame("hello")), (100, KeyboardInterrupt()),
        ], debug=False)
        self.assertIsInstance(exc, KeyboardInterrupt)
        self.assertEqual((wdt, output), ([], []))
        self.assertFalse(io.requested)
        serial.close.assert_called_once()

    def test_normal_operation_feeds_watchdog_and_deinits_h2_on_serial_failure(self):
        exc, serial, io, output, wdt = self.run_firmware([
            (0, self.frame("hello", "2" * 32)),  # ignored while entering the mode
            (2001, self.frame("hello")), (2002, self.frame("move", id=1, angle=45, direction="cw")),
            (2010, OSError("unplugged")),
        ], debug=False, transport="h2")
        self.assertIsInstance(exc, OSError)
        self.assertEqual(wdt[0], ("start", 2000, 2000))
        self.assertTrue(any(event[0] == "feed" for event in wdt))
        self.assertEqual(output[0], b"DBINDEX2 READY h2\n")
        self.assertEqual(json.loads(output[1])["session"], SESSION)
        self.assertTrue(json.loads(output[1])["configured"])
        self.assertEqual(json.loads(output[2])["state"], "home")
        self.assertFalse(io.requested)
        serial.deinit.assert_called_once()

    def test_partial_frame_timeout_does_not_poison_the_next_session(self):
        hello = self.frame("hello")
        other = "2" * 32
        _, _, io, output, _ = self.run_firmware([
            (0, hello[:20]), (5, hello[20:]), (10, b'{"v":'),
            (400, self.frame("hello", other)), (401, KeyboardInterrupt()),
        ], debug=True)
        self.assertFalse(io.requested)
        self.assertEqual([json.loads(frame)["session"] for frame in output[1:]], [SESSION, other])

    def test_manual_mode_is_advertised_by_the_runtime_but_debug_cannot_arm_it(self):
        self.assertEqual(settings.INDEX_REFERENCE, "manual")
        _, _, io, output, wdt = self.run_firmware([
            (0, self.frame("hello")), (1, self.frame("set_zero", zero=1)),
            (2, self.frame("move_relative", id=1, angle=30, direction="cw", zero=1)),
            (3, KeyboardInterrupt()),
        ], debug=True, reference=settings.INDEX_REFERENCE)
        hello, zero, move = map(json.loads, output[1:])
        self.assertEqual(hello["reference_mode"], "manual")
        self.assertIsNone(zero["zero"])
        self.assertEqual(zero["reason"], "not_configured")
        self.assertEqual(move["reason"], "manual_zero")
        self.assertFalse(io.requested)
        self.assertEqual(io.pulses, 0)
        self.assertEqual(wdt, [])

    def test_read_only_debug_never_enables_the_direction_jog(self):
        self.assertFalse(settings.COMMISSIONING_JOG)
        _, _, io, output, wdt = self.run_firmware([
            (0, self.frame("hello")), (1, self.frame("jog_test", id=1)), (2, KeyboardInterrupt()),
        ], debug=True, reference="manual", commissioning=True)
        hello, jog = map(json.loads, output[1:])
        self.assertEqual(hello["jog"], "off")
        self.assertEqual(jog["reason"], "jog_disabled")
        self.assertFalse(io.requested)
        self.assertEqual(io.pulses, 0)
        self.assertEqual(wdt, [])


class FirmwareControllerTest(unittest.TestCase):
    def setUp(self):
        self.io = FixtureIO()
        self.now = 0
        self.indexer = self.controller(enabled=True, steps_per_rev=120, cw_level=1, rpm=3)
        self.command("hello")

    def controller(self, **config):
        # 2**20 wrap lets the tests exercise tick differences around overflow.
        return Indexer(
            self.io, lambda a, b: (a + b) % (1 << 20),
            lambda a, b: ((a - b + (1 << 19)) % (1 << 20)) - (1 << 19),
            **config,
        )

    def command(self, op, session=SESSION, **kwargs):
        return self.indexer.command(
            {"v": PROTOCOL, "session": session, "op": op, **kwargs}, self.now,
        )

    def run_for(self, time_ms, *, ping=True):
        for _ in range(time_ms):
            self.now = (self.now + 1) % (1 << 20)
            if ping and self.now % 200 == 0:
                self.command("ping")
            self.indexer.tick(self.now)

    def manual_controller(self, steps=120):
        self.indexer = self.controller(
            enabled=True, steps_per_rev=steps, cw_level=1, rpm=3, reference_mode="manual",
        )
        self.io.optical_active = Mock(side_effect=AssertionError("manual mode must not read IN0"))
        self.command("hello")

    def jog_controller(self, *, permitted=False, steps=3200, cw_level=None):
        self.io.permitted = permitted
        self.io.optical_active = Mock(side_effect=AssertionError("direction jog must not read IN0"))
        self.indexer = self.controller(
            enabled=True, steps_per_rev=steps, cw_level=cw_level, rpm=3,
            reference_mode="manual", commissioning_jog=True,
        )
        self.command("hello")

    def test_direction_jog_is_a_fixed_short_move_without_configured_direction(self):
        self.jog_controller()
        self.assertEqual(self.indexer.status(BOARD)["jog"], "permit_open")
        self.io.permitted = True
        self.run_for(1)
        self.assertEqual(self.indexer.status(BOARD)["jog"], "ready")
        self.assertFalse(self.io.requested)  # restoring permission doesn't start a move
        self.assertTrue(self.command("jog_test", id=1, direction="cw", angle=359, rpm=3))
        self.run_for(149)
        self.assertEqual(self.io.pulses, 0)
        self.run_for(1_000)
        self.assertEqual(self.io.pulses, JOG_PULSE_LIMIT)
        self.assertEqual(self.io.position, -JOG_PULSE_LIMIT)  # fixed raw DIR level is 0
        self.assertEqual(self.indexer.state, "done")
        self.assertAlmostEqual(self.indexer.status(BOARD)["angle"], 3.6)
        self.assertFalse(self.io.requested)
        self.assertFalse(self.command("jog_test", id=1))
        self.io.optical_active.assert_not_called()

    def test_commissioning_cannot_enable_ab_or_accept_an_always_closed_permit(self):
        self.jog_controller(permitted=True, cw_level=1)
        self.assertFalse(self.indexer.status(BOARD)["configured"])
        self.assertEqual(self.indexer.status(BOARD)["jog"], "verify_permit")
        self.command("jog_test", id=1)
        self.assertEqual(self.indexer.reason, "jog_permit_check")
        self.io.permitted = False
        self.run_for(1)
        self.io.permitted = True
        self.command("set_zero", zero=1)
        self.assertEqual(self.indexer.reason, "not_configured")
        self.command("move_relative", id=2, angle=30, direction="cw", zero=1)
        self.assertEqual(self.indexer.reason, "manual_zero")
        self.assertFalse(self.io.requested)
        self.assertEqual(self.io.pulses, 0)
        self.command("hello", session="5" * 32)
        self.assertEqual(self.indexer.status(BOARD)["jog"], "verify_permit")

    def test_direction_jog_stops_on_permit_or_heartbeat_loss_without_resuming(self):
        for loss in ("interlock", "link"):
            with self.subTest(loss=loss):
                self.io = FixtureIO()
                self.jog_controller(steps=720)
                self.io.permitted = True
                self.command("jog_test", id=1)
                if loss == "interlock":
                    self.run_for(400)
                    self.io.permitted = False
                    self.run_for(1)
                else:
                    self.run_for(HEARTBEAT_MS, ping=False)
                self.assertEqual(self.indexer.reason, loss)
                pulses = self.io.pulses
                self.assertGreater(pulses, 0)
                self.assertLess(pulses, self.indexer.target_steps)
                self.io.permitted = True
                self.run_for(1_000)
                self.assertFalse(self.io.requested)
                self.assertEqual(self.io.pulses, pulses)

    def test_manual_zero_never_energizes_and_move_consumes_it_without_reading_in0(self):
        self.manual_controller()
        self.io.position = 47
        self.assertTrue(self.command("set_zero", zero=1))
        self.assertEqual(self.indexer.status(BOARD)["zero"], 1)
        self.assertFalse(self.io.requested)
        self.assertEqual(self.io.pulses, 0)
        self.assertTrue(self.command("move_relative", id=1, angle=45, direction="ccw", zero=1))
        self.assertIsNone(self.indexer.status(BOARD)["zero"])
        self.assertEqual(self.indexer.state, "index")
        self.run_for(3_000)
        self.assertEqual(self.io.position, 32)
        self.assertEqual(self.io.pulses, 15)
        self.assertEqual(self.indexer.status(BOARD)["angle"], 45)
        self.assertEqual(self.indexer.state, "done")
        self.assertFalse(self.io.requested)
        self.assertFalse(self.command("set_zero", zero=1))
        self.command("move_relative", id=2, angle=45, direction="cw", zero=1)
        self.assertEqual(self.indexer.reason, "manual_zero")
        self.assertEqual(self.io.pulses, 15)
        self.io.optical_active.assert_not_called()

    def test_manual_mode_cannot_run_an_optical_command_or_an_out_of_bounds_move(self):
        self.manual_controller(121)
        self.command("set_zero", zero=1)
        self.command("move", id=1, angle=90, direction="cw")
        self.assertEqual(self.indexer.reason, "reference_mode")
        self.command("set_zero", zero=2)
        self.command("move_relative", id=2, angle=181, direction="cw", zero=2)
        self.assertEqual(self.indexer.reason, "bad_target")
        self.assertFalse(self.io.requested)
        self.assertEqual(self.io.pulses, 0)
        self.command("set_zero", zero=3)
        self.command("move_relative", id=3, angle=180, direction="cw", zero=3)
        self.run_for(12_000)
        self.assertEqual(self.indexer.state, "done")
        self.assertEqual(self.io.pulses, 60)  # Rounding must not exceed half a turn.

    def test_manual_zero_validity_ends_on_permit_loss_heartbeat_or_new_session(self):
        for loss in ("permit", "heartbeat", "session", "stop"):
            with self.subTest(loss=loss):
                self.manual_controller()
                self.command("set_zero", zero=1)
                new_session = SESSION
                if loss == "permit":
                    self.io.permitted = False
                    self.run_for(1)
                    self.io.permitted = True
                elif loss == "heartbeat":
                    self.run_for(HEARTBEAT_MS + 1, ping=False)
                elif loss == "session":
                    new_session = "3" * 32
                    self.command("hello", session=new_session)
                else:
                    self.command("stop", stop="4" * 32)
                self.command("ping", session=new_session)
                self.assertIsNone(self.indexer.status(BOARD)["zero"])
                self.command("move_relative", session=new_session, id=1, angle=90, direction="cw", zero=1)
                self.assertEqual(self.indexer.reason, "manual_zero")
                self.assertFalse(self.io.requested)
                self.assertEqual(self.io.pulses, 0)

    def test_manual_move_stops_on_permit_loss_and_zero_travel_does_not_enable(self):
        self.manual_controller()
        self.command("set_zero", zero=1)
        with patch.object(self.io, "request_drive", wraps=self.io.request_drive) as request:
            self.command("move_relative", id=1, angle=0, direction="cw", zero=1)
            request.assert_called_once_with(False)
        self.assertEqual(self.indexer.state, "done")
        self.command("set_zero", zero=2)
        self.command("move_relative", id=2, angle=90, direction="cw", zero=2)
        self.run_for(400)
        pulses = self.io.pulses
        self.assertGreater(pulses, 0)
        self.io.permitted = False
        self.run_for(1)
        self.io.permitted = True
        self.run_for(500)
        self.assertEqual(self.indexer.reason, "interlock")
        self.assertEqual(self.io.pulses, pulses)
        self.assertFalse(self.io.requested)

    def test_home_from_blocked_marker_and_check_circumference_before_indexing(self):
        self.command("move", id=1, angle=90, direction="cw")
        self.run_for(149)
        self.assertEqual(self.io.pulses, 0)
        self.run_for(55_000)
        self.assertEqual(self.indexer.state, "done")
        self.assertEqual(self.io.pulses, 2 * 120 + 30)
        self.assertAlmostEqual(self.indexer.status(BOARD)["angle"], 90)
        self.assertFalse(self.io.requested)

    def test_home_only_stops_on_the_verified_optical_edge(self):
        self.io.position = 18
        self.command("move", id=1, angle=0, direction="cw")
        self.run_for(45_000)
        self.assertEqual(self.io.pulses, 2 * 120 - 18)
        self.assertEqual(self.io.position % 120, 0)
        self.assertEqual(self.indexer.state, "done")
        self.assertEqual(self.indexer.status(BOARD)["angle"], 0)
        self.assertFalse(self.io.requested)

    def test_direction_and_tick_counter_wrap(self):
        self.io.position = 18
        self.now = (1 << 20) - 300
        self.command("ping")
        self.command("move", id=1, angle=45, direction="ccw")
        self.run_for(30_000)
        self.assertEqual(self.indexer.state, "done")
        self.assertEqual(self.io.position % 120, (3 - 15) % 120)
        self.assertFalse(self.io.requested)

    def test_open_interlock_stops_and_cannot_resume(self):
        self.command("move", id=1, angle=90, direction="cw")
        self.run_for(400)
        pulses = self.io.pulses
        self.assertGreater(pulses, 0)
        self.io.permitted = False
        self.run_for(1)
        self.io.permitted = True
        self.run_for(500)
        self.assertEqual(self.indexer.reason, "interlock")
        self.assertFalse(self.io.requested)
        self.assertEqual(self.io.pulses, pulses)

    def test_last_pulse_is_followed_by_settle_and_no_further_pulses(self):
        self.command("move", id=1, angle=3, direction="cw")
        for _ in range(46_000):
            self.run_for(1)
            if self.indexer.state == "settle":
                break
        self.assertEqual(self.indexer.state, "settle")
        self.assertTrue(self.io.requested)
        pulses = self.io.pulses
        self.run_for(500)
        self.assertEqual(self.indexer.state, "done")
        self.assertEqual(self.io.pulses, pulses)
        self.assertFalse(self.io.requested)

    def test_heartbeat_expiry_stops_even_on_late_ping(self):
        self.command("move", id=1, angle=90, direction="cw")
        self.run_for(HEARTBEAT_MS - 1, ping=False)
        self.now += 1
        self.command("ping")
        self.assertEqual(self.indexer.reason, "link")
        self.assertFalse(self.io.requested)

    def test_no_or_duplicate_mark_never_reaches_index_target(self):
        for mode, reason in ((False, "no_mark"), (True, "no_mark"), (None, "bad_period")):
            with self.subTest(mode=mode):
                self.setUp()
                self.io.stuck = mode
                self.io.mark_spacing = 60
                self.command("move", id=1, angle=90, direction="cw")
                self.run_for(30_000)
                self.assertEqual(self.indexer.state, "fault")
                self.assertEqual(self.indexer.reason, reason)
                self.assertFalse(self.io.requested)

    def test_default_config_refuses_motion(self):
        self.indexer = self.controller(
            enabled=settings.MOTION_ENABLED, steps_per_rev=settings.STEPS_PER_ROTOR_REV,
            cw_level=settings.DIR_LEVEL_FOR_CW, rpm=settings.INDEX_RPM,
        )
        self.command("hello")
        self.command("move", id=1, angle=90, direction="cw")
        self.assertFalse(self.io.requested)
        self.assertEqual(self.indexer.reason, "not_configured")

    def test_stop_and_reconnect_require_a_new_command(self):
        self.command("move", id=1, angle=90, direction="cw")
        token = "2" * 32
        self.assertTrue(self.command("stop", stop=token))
        self.assertEqual(self.indexer.status(BOARD)["stop"], token)
        self.assertFalse(self.io.requested)
        self.assertFalse(self.command("move", id=1, angle=90, direction="cw"))
        self.assertTrue(self.command("hello", session="3" * 32))
        self.assertFalse(self.command("move", id=2, angle=90, direction="cw"))
        self.assertEqual(self.indexer.state, "idle")
        self.assertFalse(self.io.requested)

    def test_invalid_target_and_moving_during_settle(self):
        self.command("move", id=1, angle=float("nan"), direction="cw")
        self.assertEqual(self.indexer.reason, "bad_target")
        self.assertFalse(self.io.requested)
        self.command("move", id=2, angle=45, direction="cw")
        self.io.position = 50
        self.run_for(1)
        self.assertEqual(self.indexer.reason, "moving_at_start")
        self.assertFalse(self.io.requested)
        self.assertEqual(self.io.pulses, 0)


class IndexingPortLifecycleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.driver = Esp32Indexer()
        self.port = self.driver._port = Mock()
        self.opened = False
        self.port.isOpen.side_effect = lambda: self.opened
        self.port.open.side_effect = self._open
        self.port.close.side_effect = self._close
        self.port.error.return_value = QSerialPort.SerialPortError.NoError
        self.port.bytesToWrite.return_value = 0
        self.port.write.side_effect = len
        self.addCleanup(self.driver.shutdown)

    def _open(self, _mode):
        self.opened = True
        return True

    def _close(self):
        self.opened = False

    def test_busy_error_does_not_keep_a_session_and_user_can_reconnect(self):
        self.port.open.side_effect = None
        self.port.open.return_value = False
        self.port.errorString.return_value = "Resource busy"
        self.driver.connect_port("VIRTUAL")
        self.assertIn("占用", self.driver.message)
        self.assertFalse(self.driver.connected or self.driver._timer.isActive())
        self.port.open.side_effect = self._open
        self.driver.connect_port("VIRTUAL")
        self.assertTrue(self.opened and self.driver.connected)
        self.port.write.assert_not_called()
        self.driver.disconnect_port()
        self.port.close.assert_called_once()

    def test_error_after_open_closes_the_port(self):
        self.port.setRequestToSend.side_effect = OSError("adapter disconnected")
        self.driver.connect_port("VIRTUAL")
        self.assertIn("adapter disconnected", self.driver.message)
        self.assertFalse(self.opened or self.driver.connected or self.driver._timer.isActive())
        self.port.close.assert_called_once()

    def test_repl_prompt_or_restart_releases_port_without_retrying_motion(self):
        for data in (b"\r\n>>> ", b"DBINDEX2 READY usb\r\n"):
            with self.subTest(data=data):
                self.driver.connect_port("VIRTUAL")
                self.driver.board = BOARD
                self.driver._lock_board = BOARD
                self.port.readAll.return_value = data
                self.driver._receive()
                self.assertFalse(self.opened or self.driver.connected or self.driver._timer.isActive())
                self.assertTrue(self.driver.locked)
                self.assertIn("串口已释放", self.driver.message)
                self.port.write.assert_not_called()

    def test_shutdown_closes_port_even_when_stop_flush_raises(self):
        self.driver.connect_port("VIRTUAL")
        self.driver.board = self.driver._lock_board = BOARD
        self.port.flush.side_effect = RuntimeError("adapter disappeared")
        with self.assertRaisesRegex(RuntimeError, "adapter disappeared"):
            self.driver.shutdown()
        self.assertFalse(self.opened or self.driver.connected or self.driver._timer.isActive())
        self.assertTrue(self.driver.locked)
        self.assertEqual(json.loads(self.port.write.call_args.args[0])["op"], "stop")
        self.driver.shutdown()
        self.port.close.assert_called_once()


class IndexingSerialUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.driver = Esp32Indexer()
        self.driver._session = SESSION
        self.reply()

    def reply(self, state="idle", command_id=0, board=BOARD, **kwargs):
        self.driver._accept({
            "v": PROTOCOL, "session": self.driver._session, "board": board,
            "state": state, "id": command_id, "optical": False,
            "permit": True, "configured": True, "angle": 0, "reason": "",
            **kwargs,
        })

    def reply_manual(self, state="idle", command_id=0, *, zero=None, **kwargs):
        self.reply(state, command_id, reference_mode="manual", zero=zero, **kwargs)

    def test_direction_jog_without_a_job_requires_permit_and_confirmation(self):
        page = RotorIndexingPage(self.driver)
        try:
            self.assertFalse(page.jog_button.isEnabled())  # no capability from the old firmware
            self.reply_manual(configured=False, jog="verify_permit")
            self.assertFalse(page.jog_button.isEnabled())
            self.assertIn("不可短接", page.preview.text())
            self.reply_manual(configured=False, jog="ready")
            self.assertTrue(page.jog_button.isEnabled())
            self.assertFalse(page.set_zero.isEnabled())
            self.assertIsNone(page.job)
            page.set_measurement_busy(True)
            self.assertFalse(page.jog_button.isEnabled())
            page.set_measurement_busy(False)

            def permit_opens(box):
                self.assertEqual(box.defaultButton(), box.button(QMessageBox.No))
                self.assertIn("负载已脱开", box.informativeText())
                self.reply_manual(configured=False, jog="permit_open", permit=False)
                return QMessageBox.Yes

            with patch.object(self.driver, "_send", return_value=True) as send:
                with patch.object(QMessageBox, "exec", return_value=QMessageBox.No):
                    page.jog_button.click()
                with patch.object(QMessageBox, "exec", permit_opens):
                    page.jog_button.click()
                send.assert_not_called()
                self.reply_manual(configured=False, jog="ready")
                with patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes):
                    page.jog_button.click()
                send.assert_called_once_with("jog_test", id=1)
                self.assertTrue(self.driver.locked)
                self.assertTrue(page.stop_motion.isEnabled())
                self.assertFalse(page.jog_button.isEnabled())
                self.reply_manual("done", 1, configured=False, jog="ready", angle=3.6)
                self.assertIn("顺时针，方向参数记 0", page.motion_status.text())
                self.assertIn("逆时针记 1", page.motion_status.text())
        finally:
            page.close()

    def test_stale_idle_or_stop_reply_never_releases_inflight_motion(self):
        with patch.object(self.driver, "_send", return_value=True) as send:
            self.assertTrue(self.driver.move(70, "cw"))
            send.assert_called_once_with("move", id=1, angle=70, direction="cw")
            self.driver.stop()
            self.reply()
            self.reply("stopped", 0, stop="7" * 32)
            self.assertTrue(self.driver.locked)
            self.reply("home", 1)
            self.assertTrue(self.driver.locked)
            send.reset_mock()
            self.driver._poll()
            send.assert_called_once_with("stop", stop=self.driver._stop_token)
            self.reply("stopped", 1, stop=self.driver._stop_token)
            self.assertFalse(self.driver.locked)
            self.assertTrue(self.driver.ready)

    def test_lost_motion_requires_same_board_session_before_unlock(self):
        with patch.object(self.driver, "_send", return_value=True):
            self.assertTrue(self.driver.move(70, "cw"))
        self.driver.disconnect_port("link lost")
        self.assertTrue(self.driver.locked)
        self.assertFalse(self.driver.ready)
        self.driver._session = "4" * 32
        self.reply(board="112233445566")
        self.assertFalse(self.driver.connected)
        self.assertTrue(self.driver.locked)
        self.driver._session = "5" * 32
        self.reply()
        self.assertFalse(self.driver.locked)
        self.assertTrue(self.driver.ready)

    def test_missing_move_ack_requests_stop_instead_of_resending_motion(self):
        with patch.object(self.driver, "_send", return_value=True) as send:
            self.driver.move(70, "cw")
            self.driver._move_sent_at -= 0.9
            self.driver._poll()
            self.assertTrue(self.driver.stopping)
            self.assertEqual([call.args[0] for call in send.call_args_list], ["move", "stop"])

    def test_legacy_h5_firmware_cannot_enable_the_new_controls(self):
        self.driver.disconnect_port()
        self.driver._session = SESSION
        self.reply(v="DBINDEX1")
        self.assertIsNone(self.driver.board)
        self.assertFalse(self.driver.ready)
        self.reply()
        self.assertTrue(self.driver.ready)

    def test_port_list_prioritizes_ch340_like_the_vision_project(self):
        def port(name, desc="", vid=None):
            return SimpleNamespace(
                portName=lambda: name, systemLocation=lambda: name, description=lambda: desc,
                manufacturer=lambda: "", hasVendorIdentifier=lambda: vid is not None,
                vendorIdentifier=lambda: vid,
            )
        with patch("drivers.esp32_indexer.QSerialPortInfo.availablePorts", return_value=[
            port("COM1"), port("COM2", "USB Serial"), port("COM8", "USB-SERIAL CH340", 0x1A86),
        ]):
            self.assertEqual(self.driver.ports(), [
                ("COM8", "USB-SERIAL CH340"), ("COM2", "USB Serial"), ("COM1", ""),
            ])

    def test_vision_banner_reports_incompatible_firmware_and_never_enables_motion(self):
        self.driver.disconnect_port()
        self.driver._session = SESSION
        with patch.object(self.driver._port, "readAll", return_value=b"DM542 vision platform ready\r\n"):
            self.driver._receive()
        self.assertFalse(self.driver.ready)
        self.driver._last_reply = time.monotonic() - 6
        self.driver._poll()
        self.assertIn("视觉", self.driver.message)
        self.assertIn("握手失败", self.driver.message)
        self.assertFalse(self.driver.connected)

    def test_page_demands_job_plane_tool_and_measurement_idle(self):
        self.reply_manual()
        page = RotorIndexingPage(self.driver)
        try:
            left = page.position_buttons["left"]
            right = page.position_buttons["right"]
            self.assertFalse(left.isEnabled())
            page.set_job(removal_job("S1", "M1", "cw", make_result()))
            self.assertFalse(left.isEnabled())
            page.offsets["left"].setValue(0)
            self.assertFalse(left.isEnabled())
            with patch.object(self.driver, "_send", return_value=True):
                page.set_zero.click()
            self.reply_manual(zero=1)
            self.assertTrue(left.isEnabled())
            self.assertIn("145.0°", left.toolTip())
            page.set_measurement_busy(True)
            self.assertFalse(left.isEnabled())
            page.set_measurement_busy(False)
            self.reply_manual(zero=1)  # stale confirmation must not re-arm anything
            self.assertFalse(left.isEnabled())
            page.offsets["right"].setValue(0)
            self.assertFalse(right.isEnabled())
            page.set_job(removal_job("S2", "M2", "cw", make_result()))
            self.assertEqual(page.offsets["left"].value(), -0.1)
        finally:
            page.close()

    def test_direct_buttons_keep_firmware_gate_and_recheck_permit_after_confirmation(self):
        self.reply_manual()
        page = RotorIndexingPage(self.driver)
        try:
            page.set_job(removal_job("S1", "M1", "cw", make_result()))
            page.offsets["left"].setValue(0)
            left = page.position_buttons["left"]
            self.reply_manual(configured=False, permit=True)
            self.assertFalse(left.isEnabled())
            self.assertFalse(page.set_zero.isEnabled())
            self.assertIn("只读", page.preview.text())
            self.reply_manual(configured=True, permit=True)

            def permit_opens(_box):
                self.reply_manual(permit=False)
                return QMessageBox.Yes

            with patch.object(self.driver, "_send", return_value=True) as send, patch.object(
                QMessageBox, "exec", permit_opens,
            ):
                page.set_zero.click()
                self.reply_manual(zero=1)
                self.assertTrue(left.isEnabled())
                send.reset_mock()
                left.click()
                send.assert_not_called()
            self.assertFalse(left.isEnabled())
            self.assertIn("硬件定位许可未闭合", page.preview.text())
            self.reply_manual(zero=1)
            self.assertFalse(left.isEnabled())
        finally:
            page.close()

    def test_manual_reference_works_without_esp32_and_never_moves(self):
        self.driver.disconnect_port()
        page = RotorIndexingPage(self.driver)
        try:
            result = DualPlaneCorrection(
                9000.0, PlaneCorrection(.015, 3.0, 35),
                PlaneCorrection(.020, 4.0, 255),
            )
            with patch.object(self.driver, "_send", return_value=True) as send:
                page.set_job(removal_job("S1", "M1", "cw", result), restored=True)
                self.assertIn("填写实测刀位角", page.manual_reference.text())
                page.top_zero.click()
                note = page.manual_reference.text()
                self.assertIn("左校正面 A：顺时针转 145.0°", note)
                self.assertIn("右校正面 B：逆时针转 75.0°", note)
                self.assertIn("不累计", note)
                self.assertFalse(page.set_zero.isEnabled())
                for button in page.position_buttons.values():
                    self.assertFalse(button.isEnabled())
                    button.click()
                send.assert_not_called()
        finally:
            page.close()

    def test_extrapolation_warns_and_still_requires_confirmation_and_hardware_permit(self):
        self.reply_manual()
        page = RotorIndexingPage(self.driver)
        try:
            result = make_result()
            result = replace(result, left=replace(result.left, trial_multiple=5.1))
            with patch.object(self.driver, "_send", return_value=True) as send:
                page.set_job(removal_job("S1", "M1", "cw", result))
                page.offsets["left"].setValue(0)
                left = page.position_buttons["left"]
                self.assertIn("外推（试重不平衡量的 5.1 倍）", page.sides["left"].text())
                self.assertNotIn("外推", page.sides["right"].text())
                send.assert_not_called()
                self.reply_manual(permit=False)
                self.assertFalse(left.isEnabled())
                left.click()
                send.assert_not_called()
                self.reply_manual(permit=True)
                page.set_zero.click()
                self.reply_manual(zero=1)
                self.assertTrue(left.isEnabled())
                send.reset_mock()

                def cancel_after_check(box):
                    self.assertIn("5.1 倍", box.informativeText())
                    self.assertIn("3.000 mg、215.0°", box.informativeText())
                    self.assertEqual(box.defaultButton(), box.button(QMessageBox.No))
                    return QMessageBox.No

                with patch.object(QMessageBox, "exec", cancel_after_check):
                    left.click()
                send.assert_not_called()
                with patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes):
                    left.click()
                send.assert_called_once_with("move_relative", id=1, angle=145, direction="cw", zero=1)
        finally:
            page.close()

    def test_legacy_firmware_cannot_turn_and_manual_zero_requires_an_ack_without_moving(self):
        page = RotorIndexingPage(self.driver)
        try:
            self.assertFalse(page.set_zero.isEnabled())
            page.set_job(removal_job("S1", "M1", "ccw", make_result()))
            page.offsets["left"].setValue(0)
            left = page.position_buttons["left"]
            with patch.object(self.driver, "_send", return_value=True) as send:
                self.assertFalse(page.set_zero.isEnabled())
                self.assertIn("不支持手动设零", page.preview.text())
                page.set_zero.click()
                left.click()
                send.assert_not_called()

                self.reply_manual()
                self.assertTrue(page.set_zero.isEnabled())
                page.set_zero.click()
                send.assert_called_once_with("set_zero", zero=1)
                self.assertFalse(left.isEnabled())
                self.reply_manual(zero=2)  # not the zero we requested
                self.assertFalse(left.isEnabled())
                self.reply_manual(zero=1)
                self.assertTrue(left.isEnabled())
                self.assertFalse(self.driver.locked)
                send.assert_called_once_with("set_zero", zero=1)
        finally:
            page.close()

    def test_top_zero_preset_sends_no_motion_and_both_faces_use_the_same_zero(self):
        self.reply_manual()
        page = RotorIndexingPage(self.driver)
        try:
            result = DualPlaneCorrection(
                9000.0, PlaneCorrection(.015, 3.0, 35),
                PlaneCorrection(.020, 4.0, 255),
            )
            page.set_job(removal_job("S1", "M1", "cw", result))
            with patch.object(self.driver, "_send", return_value=True) as send, patch.object(
                QMessageBox, "exec", return_value=QMessageBox.Yes,
            ):
                page.top_zero.click()
                self.assertEqual([field.value() for field in page.offsets.values()], [0, 0])
                send.assert_not_called()
                self.assertIn("刀位 0°", page.position_buttons["left"].toolTip())
                page.set_zero.click()
                self.reply_manual(zero=1)
                page.position_buttons["left"].click()
                send.assert_called_with("move_relative", id=1, angle=145, direction="cw", zero=1)
                self.assertFalse(page.top_zero.isEnabled())
                self.assertFalse(page.position_buttons["right"].isEnabled())
                self.reply_manual("done", 1, angle=145)
                self.assertIn("左校正面 A", page.motion_status.text())
                self.assertFalse(page.position_buttons["right"].isEnabled())
                page.set_zero.click()
                self.reply_manual(command_id=1, zero=2)
                page.position_buttons["right"].click()
                send.assert_called_with("move_relative", id=2, angle=75, direction="ccw", zero=2)
                self.reply_manual("done", 2, angle=75)
                self.assertIn("右校正面 B", page.motion_status.text())
        finally:
            page.close()

    def test_manual_zero_cannot_revive_after_reply_timeout_job_change_or_reconnect(self):
        self.reply_manual()
        page = RotorIndexingPage(self.driver)
        try:
            page.set_job(removal_job("S1", "M1", "cw", make_result()))
            page.offsets["left"].setValue(0)
            left = page.position_buttons["left"]
            with patch.object(self.driver, "_send", return_value=True) as send:
                page.set_zero.click()
                self.driver._zero_sent_at -= 1.0
                self.driver._poll()
                self.reply_manual(zero=1)
                self.assertFalse(left.isEnabled())
                page.set_zero.click()
                self.reply_manual(zero=2)
                self.assertTrue(left.isEnabled())
                page.set_job(removal_job("S2", "M1", "cw", make_result()))
                self.reply_manual(zero=2)
                self.assertFalse(left.isEnabled())
                page.set_zero.click()
                self.reply_manual(zero=3)
                self.assertTrue(left.isEnabled())
                self.driver.disconnect_port()
                self.driver._session = "5" * 32
                self.reply_manual()
                self.assertFalse(left.isEnabled())
                self.assertCountEqual([call.args[0] for call in send.call_args_list], [
                    "set_zero", "ping", "set_zero", "set_zero",
                ])
        finally:
            page.close()
