"""Site commissioning values. Motor movement stays off as delivered."""

# "usb" uses the board's CH340C USB-C / MicroPython UART0 console, like
# the vision host. Use "h2" for a separate 3.3 V adapter on UART2 instead.
SERIAL_TRANSPORT = "usb"

# Read-only bench/maintenance mode: leave the console available after Ctrl+C.
# False keeps the hardware watchdog active during normal operation. Debug
# mode never enables motion, regardless of the other settings below.
DEBUG_MODE = True
MOTION_ENABLED = False
# Optional unloaded direction check. Requires watchdog and the real IN1
# permit. When selected, it disallows production A/B moves.
COMMISSIONING_JOG = False
# Manual placement on the separate fixture, no IN0 signal required. An
# existing optical integration can still select "optical" explicitly.
INDEX_REFERENCE = "manual"
# Actual STEP edges per one revolution of the ROTOR (including reduction).
# Site: SY57STH76-2804A (1.8 deg/step), SDH2-35A, 1:1 direct coupling.
# 200 full steps/rev x 16; confirm actual DIP SW4 ON / SW5 ON / SW6 OFF.
STEPS_PER_ROTOR_REV = 3200
# Verified GPIO14 (CN10-2 E_PWM1) level for CW motion viewed from A (0 or 1).
DIR_LEVEL_FOR_CW = None
# Trial cap in the controller is 3 RPM; this is not a machine safety rating.
INDEX_RPM = 1.0
