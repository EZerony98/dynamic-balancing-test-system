"""Local, bounded indexer. Uses a hardware-independent IO contract."""

from math import ceil


# Version 2 uses the board's translated, active-low STEP output.
PROTOCOL = "DBINDEX2"
ACTIVE = ("home", "verify", "index", "settle")
HEARTBEAT_MS = 800
HOME_DEBOUNCE_MS = 5
DRIVE_SETTLE_MS = 150
FINAL_SETTLE_MS = 150
JOG_PULSE_LIMIT = 32
JOG_ANGLE_LIMIT_DEG = 5


def token(value):
    return isinstance(value, str) and len(value) == 32 and all(
        c in "0123456789abcdef" for c in value
    )


class Indexer:
    def __init__(self, io, ticks_add, ticks_diff, *, enabled, steps_per_rev, cw_level, rpm,
                 reference_mode="optical", commissioning_jog=False):
        self.io = io
        self.add = ticks_add
        self.diff = ticks_diff
        self.io.request_drive(False)
        if reference_mode not in ("manual", "optical"):
            raise ValueError("INDEX_REFERENCE must be 'manual' or 'optical'")
        self.reference_mode = reference_mode
        valid_steps = type(steps_per_rev) is int and 1 <= steps_per_rev <= 20_000
        self.configured = (
            enabled is True and commissioning_jog is not True and valid_steps
            and type(cw_level) is int and cw_level in (0, 1)
            and type(rpm) in (float, int) and 1 <= rpm <= 3
        )
        self.steps_per_rev = steps_per_rev if valid_steps else 0
        self.cw_level = cw_level
        self.period = max(4, ceil(60_000 / (rpm * steps_per_rev))) if self.configured else 0
        self._step_period = self.period
        self._jog_steps = min(JOG_PULSE_LIMIT, self.steps_per_rev * JOG_ANGLE_LIMIT_DEG // 360)
        self._jog_configured = (
            reference_mode == "manual" and commissioning_jog is True and self._jog_steps > 0
        )
        self._jog_permit_open_seen = False
        self.tolerance = max(2, ceil(self.steps_per_rev * 0.01))
        self.search_limit = self.steps_per_rev + max(3, ceil(self.steps_per_rev * 0.05))
        self.session = None
        self.command_id = 0
        self.stop_token = None
        self.last_ping = 0
        self.state = "idle"
        self.reason = ""
        self.target_steps = self.index_steps = 0
        self.zero_id = None
        self._last_zero_id = 0

    def _end(self, state, reason=""):
        self.io.request_drive(False)
        self.zero_id = None
        self.state = state
        self.reason = reason

    def abort(self, reason):
        self._end("fault", reason)

    def _settle(self, now):
        self.state = "settle"
        self.settled_at = self.add(now, max(FINAL_SETTLE_MS, self._step_period))

    def _jog_status(self):
        if not self._jog_configured:
            return "off"
        if not self.io.permit():
            return "permit_open"
        return "ready" if self._jog_permit_open_seen else "verify_permit"

    def _start_jog(self, now):
        if not self._jog_configured:
            self.abort("jog_disabled")
        elif not self.io.permit():
            self.abort("interlock")
        elif not self._jog_permit_open_seen:
            self.abort("jog_permit_check")
        elif self.diff(now, self.last_ping) >= HEARTBEAT_MS:
            self.abort("link")
        else:
            # One fixed DIR=0 test, at no more than 1 RPM, with no remotely
            # supplied speed, direction, duration or angle.
            self.target_steps = self._jog_steps
            self._step_period = max(4, ceil(60_000 / self.steps_per_rev))
            self.next_step = self.add(now, DRIVE_SETTLE_MS)
            self.deadline = self.add(now, self.target_steps * (self._step_period + 4) + 2_000)
            self.io.set_direction(0)
            self.state = "index"
            self.reason = ""
            self.io.request_drive(True)

    def _expire_zero(self, now):
        if self.zero_id is not None and (
            not self.io.permit() or self.diff(now, self.last_ping) >= HEARTBEAT_MS
        ):
            self.zero_id = None

    def _start(self, now, angle, direction, *, relative=False):
        if not self.configured:
            self.abort("not_configured")
        elif not self.io.permit():
            self.abort("interlock")
        else:
            self._step_period = self.period
            self.target_steps = int(angle / 360 * self.steps_per_rev + 0.5) % self.steps_per_rev
            self.index_steps = 0
            self.settled_at = self.add(now, DRIVE_SETTLE_MS)
            self.next_step = self.settled_at
            if relative:
                self.target_steps = min(self.target_steps, self.steps_per_rev // 2)
                if not self.target_steps:
                    self._end("done")
                    return
                step_bound = self.target_steps
                self.state = "index"
            else:
                self.home_steps = 0
                self.edge_candidate_at = now
                self.edge_candidate = self.io.optical_active()
                self.saw_clear = False
                step_bound = 3 * self.search_limit
                self.state = "home"
            # A wall-clock bound in addition to the per-stage step bounds.
            self.deadline = self.add(now, step_bound * (self.period + 4) + 2_000)
            self.io.set_direction(self.cw_level if direction == "cw" else 1 - self.cw_level)
            self.reason = ""
            self.io.request_drive(True)

    def command(self, message, now):
        if not isinstance(message, dict) or message.get("v") != PROTOCOL:
            return False
        session = message.get("session")
        if not token(session):
            return False
        op = message.get("op")
        if op == "hello":
            if session != self.session:
                # A new session always invalidates any old move.
                self._end("idle")
                self.session = session
                self.command_id = 0
                self.stop_token = None
                self.target_steps = self.index_steps = 0
                self._last_zero_id = 0
                self._jog_permit_open_seen = self._jog_configured and not self.io.permit()
            self._expire_zero(now)
            if self.state not in ACTIVE:
                self.last_ping = now
            return True
        if session != self.session:
            return False
        self._expire_zero(now)
        if op == "stop":
            self._end("stopped", "operator")
            self.stop_token = message.get("stop")
            if not token(self.stop_token):
                self.stop_token = None
        elif op == "ping":
            # Do not use a late ping to revive an expired move.
            if self.state in ACTIVE and self.diff(now, self.last_ping) >= HEARTBEAT_MS:
                self.abort("link")
        elif op == "set_zero":
            zero_id = message.get("zero")
            if (
                self.reference_mode != "manual" or self.state in ACTIVE
                or type(zero_id) is not int or not self._last_zero_id < zero_id <= 0x7fffffff
            ):
                return False
            self._last_zero_id = zero_id
            if not self.configured:
                self.abort("not_configured")
            elif not self.io.permit():
                self.abort("interlock")
            elif self.diff(now, self.last_ping) >= HEARTBEAT_MS:
                self.abort("link")
            else:
                # Coordinate latch only: STEP stays idle and the drive stays off.
                self._end("idle")
                self.target_steps = self.index_steps = 0
                self.stop_token = None
                self.zero_id = zero_id
        elif op in ("move", "move_relative", "jog_test"):
            command_id = message.get("id")
            if type(command_id) is not int or command_id != self.command_id + 1:
                return False
            if self.state in ACTIVE:
                self.abort("unexpected_move")
            elif op == "jog_test":
                self.command_id = command_id
                self.stop_token = self.zero_id = None
                self.target_steps = self.index_steps = 0
                self._start_jog(now)
            else:
                self.command_id = command_id
                self.stop_token = None
                self.target_steps = self.index_steps = 0
                angle, direction = message.get("angle"), message.get("direction")
                relative = op == "move_relative"
                zero_id, self.zero_id = self.zero_id, None
                if relative != (self.reference_mode == "manual"):
                    self.abort("reference_mode")
                elif type(angle) not in (int, float) or not 0 <= angle < 360 or (
                    relative and angle > 180
                ) or direction not in ("cw", "ccw"):
                    self.abort("bad_target")
                elif self.diff(now, self.last_ping) >= HEARTBEAT_MS:
                    self.abort("link")
                elif relative and not self.io.permit():
                    self.abort("interlock")
                elif relative and (
                    zero_id is None or type(message.get("zero")) is not int or message["zero"] != zero_id
                ):
                    self.abort("manual_zero")
                else:
                    self._start(now, angle, direction, relative=relative)
        else:
            return False
        self.last_ping = now
        return True

    def tick(self, now):
        if self._jog_configured and self.session is not None and not self.io.permit():
            self._jog_permit_open_seen = True
        if self.state not in ACTIVE:
            self._expire_zero(now)
            return
        if not self.io.permit():
            self.abort("interlock")
            return
        if self.diff(now, self.last_ping) >= HEARTBEAT_MS:
            self.abort("link")
            return
        if self.diff(now, self.deadline) >= 0:
            self.abort("timeout")
            return
        if self.state == "settle":
            if self.diff(now, self.settled_at) >= 0:
                self._end("done")
            return
        if self.state == "home" and self.diff(now, self.settled_at) < 0:
            if self.io.optical_active() != self.edge_candidate:
                self.abort("moving_at_start")
            return

        if self.state in ("home", "verify"):
            active = self.io.optical_active()
            if active != self.edge_candidate:
                self.edge_candidate, self.edge_candidate_at = active, now
            stable = self.diff(now, self.edge_candidate_at) >= HOME_DEBOUNCE_MS
            if not active and stable:
                self.saw_clear = True
            # Stop stepping while confirming a possible falling edge so debounce
            # doesn't shift the recorded zero by several steps.
            if active and self.saw_clear:
                if not stable:
                    return
                self.saw_clear = False
                if self.state == "home":
                    self.home_steps = 0
                    self.state = "verify"
                elif abs(self.home_steps - self.steps_per_rev) > self.tolerance:
                    self.abort("bad_period")
                    return
                elif not self.target_steps:
                    self._settle(now)
                    return
                else:
                    self.state = "index"
                self.next_step = self.add(now, self._step_period)
                return
            if self.home_steps >= self.search_limit:
                self.abort("no_mark")
                return

        if self.diff(now, self.next_step) < 0:
            return
        if not self.io.pulse_step():
            self.abort("interlock")
            return
        # No catch-up bursts if serial or the interpreter delayed a tick.
        self.next_step = self.add(now, self._step_period)
        if self.state == "index":
            self.index_steps += 1
            if self.index_steps >= self.target_steps:
                self._settle(now)
        else:
            self.home_steps += 1

    def status(self, board):
        return {
            "v": PROTOCOL, "session": self.session, "board": board,
            "state": self.state, "id": self.command_id, "reason": self.reason,
            "stop": self.stop_token,
            "permit": self.io.permit(),
            "optical": self.reference_mode == "optical" and self.io.optical_active(),
            "configured": self.configured,
            "jog": self._jog_status(),
            "reference_mode": self.reference_mode, "zero": self.zero_id,
            "angle": 360 * self.index_steps / self.steps_per_rev if self.steps_per_rev else 0,
        }
