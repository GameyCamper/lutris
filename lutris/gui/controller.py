"""Controller/gamepad navigation support for the main Lutris window.

Reads Linux evdev input devices directly (no external Python dependency) on a
background thread and dispatches normalized navigation actions to the GTK main
loop.
"""

from __future__ import annotations

import fcntl
import glob
import os
import struct
import threading
import time
from selectors import DefaultSelector, EVENT_READ
from typing import Callable

from gi.repository import GLib

from lutris.util.log import logger

# Semantic actions
ACTION_UP = "up"
ACTION_DOWN = "down"
ACTION_LEFT = "left"
ACTION_RIGHT = "right"
ACTION_ACCEPT = "accept"
ACTION_BACK = "back"

# Linux input event constants (from linux/input-event-codes.h / input.h)
EV_KEY = 0x01
EV_ABS = 0x03
EV_SYN = 0x00

BTN_A = 0x130      # BTN_SOUTH: A on Xbox, Cross on PlayStation
BTN_B = 0x131      # BTN_EAST: B on Xbox, Circle on PlayStation
BTN_SOUTH = BTN_A
BTN_EAST = BTN_B
BTN_NORTH = 0x133
BTN_WEST = 0x134
BTN_TL = 0x136
BTN_TR = 0x137
BTN_SELECT = 0x13A
BTN_START = 0x13B
BTN_MODE = 0x13C
BTN_THUMBL = 0x13D
BTN_THUMBR = 0x13E
BTN_GAMEPAD = 0x130
BTN_JOYSTICK = 0x120
BTN_DPAD_UP = 0x220
BTN_DPAD_DOWN = 0x221
BTN_DPAD_LEFT = 0x222
BTN_DPAD_RIGHT = 0x223

ABS_X = 0x00
ABS_Y = 0x01
ABS_HAT0X = 0x10
ABS_HAT0Y = 0x11

GAMEPAD_BUTTONS = {
    BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST,
    BTN_TL, BTN_TR, BTN_SELECT, BTN_START, BTN_MODE, BTN_THUMBL, BTN_THUMBR,
    BTN_GAMEPAD, BTN_JOYSTICK,
}
DPAD_BUTTONS = {BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT}

# Axis deadzone for analog sticks (evdev values are usually -32768..32767)
AXIS_DEADZONE = 16000
# Repeat timing (milliseconds)
REPEAT_INITIAL_DELAY = 400
REPEAT_INTERVAL = 120

_IOC_READ = 2
_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_TYPE_SHIFT = _IOC_NRBITS
_IOC_SIZE_SHIFT = _IOC_TYPEBITS + _IOC_NRBITS
_IOC_DIR_SHIFT = _IOC_SIZEBITS + _IOC_TYPEBITS + _IOC_NRBITS


def _ioc(dir_: int, type_: str, nr: int, size: int) -> int:
    return (dir_ << _IOC_DIR_SHIFT) | (ord(type_) << _IOC_TYPE_SHIFT) | (nr << 0) | (size << _IOC_SIZE_SHIFT)


def EVIOCGNAME(length: int) -> int:
    return _ioc(_IOC_READ, "E", 0x06, length)


def EVIOCGBIT(ev_type: int, length: int) -> int:
    return _ioc(_IOC_READ, "E", 0x20 + ev_type, length)

# struct input_event { struct timeval time; __u16 type; __u16 code; __s32 value; }
# timeval uses native longs, so the struct is 24 bytes on 64-bit and 16 on 32-bit.
_EVENT_FORMAT = "@qqHHi" if struct.calcsize("@l") == 8 else "@llHHi"
EVENT_SIZE = struct.calcsize(_EVENT_FORMAT)


class _InputDevice:
    """Minimal pure-Python reader for a Linux /dev/input/eventN device."""

    def __init__(self, path: str, fd: int):
        self.path = path
        self.fd = fd
        self.name = self._get_name()
        self.key_codes = self._get_key_codes()
        self.abs_codes = self._get_abs_codes()

    def _get_name(self) -> str:
        buf = bytearray(256)
        try:
            length = fcntl.ioctl(self.fd, EVIOCGNAME(len(buf)), buf)
            return bytes(buf[:length]).split(b"\0", 1)[0].decode("utf-8", "replace")
        except OSError:
            return ""

    def _get_bitmask(self, ev_type: int, max_code: int) -> set[int]:
        size = (max_code + 8) // 8
        buf = bytearray(size)
        try:
            fcntl.ioctl(self.fd, EVIOCGBIT(ev_type, size), buf)
        except OSError:
            return set()
        return {code for code in range(max_code) if buf[code // 8] & (1 << (code % 8))}

    def _get_key_codes(self) -> set[int]:
        return self._get_bitmask(EV_KEY, 0x300)

    def _get_abs_codes(self) -> set[int]:
        return self._get_bitmask(EV_ABS, 0x40)

    @property
    def is_gamepad(self) -> bool:
        has_buttons = bool(self.key_codes & GAMEPAD_BUTTONS)
        has_dpad = bool(self.key_codes & DPAD_BUTTONS)
        has_hat = ABS_HAT0X in self.abs_codes or ABS_HAT0Y in self.abs_codes
        has_stick = ABS_X in self.abs_codes and ABS_Y in self.abs_codes
        return has_buttons or has_dpad or has_hat or has_stick

    def read(self) -> list[tuple[int, int, int]]:
        """Return pending (type, code, value) events without blocking."""
        try:
            data = os.read(self.fd, EVENT_SIZE * 64)
        except BlockingIOError:
            return []
        except OSError:
            raise
        events = []
        for offset in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
            _sec, _usec, ev_type, code, value = struct.unpack_from(_EVENT_FORMAT, data, offset)
            events.append((ev_type, code, value))
        return events

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


class ControllerNavigation:
    """Watches gamepads and emits high-level navigation actions."""

    def __init__(self, callback: Callable[[str], None]):
        self.callback = callback
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._devices: list[_InputDevice] = []
        self._pressed_actions: set[str] = set()
        self._repeat_source_id: int | None = None
        self._repeat_action: str | None = None
        self._lock = threading.RLock()
        self._rescan_interval = 2.0
        self._open_errors_logged: set[str] = set()
        self.left_stick_enabled = True

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._devices = self._open_devices()
        if self._devices:
            logger.info(
                "Controller navigation enabled for %d device(s): %s",
                len(self._devices),
                ", ".join(f"{d.name or d.path} ({d.path})" for d in self._devices),
            )
        else:
            logger.info(
                "Controller navigation: no usable gamepad devices found "
                "(check permissions on /dev/input/event*)"
            )
        self._thread = threading.Thread(target=self._read_loop, name="lutris-controller-nav", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self._thread = None
        self._cancel_repeat()
        for dev in self._devices:
            dev.close()
        self._devices = []

    def _open_devices(self) -> list[_InputDevice]:
        devices: list[_InputDevice] = []
        for path in sorted(glob.glob("/dev/input/event*")):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as ex:
                if path not in self._open_errors_logged:
                    self._open_errors_logged.add(path)
                    logger.debug("Cannot open input device %s: %s", path, ex)
                continue
            try:
                dev = _InputDevice(path, fd)
                logger.debug(
                    "Input device %s (%s): keys=%d abs=%s is_gamepad=%s",
                    path, dev.name, len(dev.key_codes), sorted(dev.abs_codes), dev.is_gamepad,
                )
                if dev.is_gamepad:
                    devices.append(dev)
                else:
                    dev.close()
            except Exception:
                os.close(fd)
        return devices

    def _dispatch(self, action: str) -> None:
        GLib.idle_add(self._safe_callback, action)

    def _safe_callback(self, action: str) -> bool:
        try:
            self.callback(action)
        except Exception:
            logger.exception("Controller navigation callback failed for action %s", action)
        return False

    def _read_loop(self) -> None:
        selector = DefaultSelector()
        try:
            self._register_devices(selector)
            last_rescan = 0.0
            while not self._stop_event.is_set():
                if not selector.get_map():
                    if self._stop_event.wait(self._rescan_interval):
                        break
                    self._rescan(selector)
                    continue

                try:
                    events = selector.select(timeout=0.5)
                except OSError as ex:
                    logger.warning("Controller navigation select failed: %s", ex)
                    self._stop_event.wait(0.2)
                    continue
                for key, _mask in events:
                    dev: _InputDevice = key.data
                    try:
                        for ev_type, code, value in dev.read():
                            self._handle_event(dev, ev_type, code, value)
                    except OSError:
                        logger.info("Controller device disconnected: %s", dev.path)
                        try:
                            selector.unregister(dev.fd)
                        except Exception:
                            pass
                        dev.close()
                        with self._lock:
                            if dev in self._devices:
                                self._devices.remove(dev)

                now = time.monotonic()
                if now - last_rescan >= self._rescan_interval:
                    last_rescan = now
                    self._rescan(selector)
        finally:
            selector.close()

    def _register_devices(self, selector) -> None:
        for dev in self._devices:
            try:
                selector.register(dev.fd, EVENT_READ, dev)
            except Exception as ex:
                logger.warning("Cannot monitor input device %s: %s", dev.path, ex)

    def _rescan(self, selector) -> None:
        existing_paths = {dev.path for dev in self._devices}
        for dev in self._open_devices():
            if dev.path in existing_paths:
                dev.close()
                continue
            logger.info("Controller navigation: new device %s (%s)", dev.name or dev.path, dev.path)
            self._devices.append(dev)
            try:
                selector.register(dev.fd, EVENT_READ, dev)
            except Exception as ex:
                logger.warning("Cannot monitor input device %s: %s", dev.path, ex)

    def _handle_event(self, dev: _InputDevice, ev_type: int, code: int, value: int) -> None:
        logger.debug("Controller event: type=%s code=%s value=%s dev=%s", ev_type, code, value, dev.name or dev.path)
        if ev_type == EV_KEY:
            self._handle_key_event(code, value)
        elif ev_type == EV_ABS:
            self._handle_abs_event(code, value)

    def _handle_key_event(self, code: int, value: int) -> None:
        # value: 1 press, 0 release, 2 hold/repeat from kernel (we manage our own)
        if value not in (0, 1):
            return
        pressed = value == 1

        action = None
        if code == BTN_SOUTH:
            action = ACTION_ACCEPT
        elif code == BTN_EAST:
            action = ACTION_BACK
        elif code == BTN_DPAD_UP:
            action = ACTION_UP
        elif code == BTN_DPAD_DOWN:
            action = ACTION_DOWN
        elif code == BTN_DPAD_LEFT:
            action = ACTION_LEFT
        elif code == BTN_DPAD_RIGHT:
            action = ACTION_RIGHT

        if action is None:
            return

        if action in (ACTION_ACCEPT, ACTION_BACK):
            if pressed:
                self._dispatch(action)
            return

        self._set_direction_state(action, pressed)

    def _handle_abs_event(self, code: int, value: int) -> None:
        if code == ABS_HAT0Y:
            self._set_direction_state(ACTION_UP, value < 0)
            self._set_direction_state(ACTION_DOWN, value > 0)
            return
        if code == ABS_HAT0X:
            self._set_direction_state(ACTION_LEFT, value < 0)
            self._set_direction_state(ACTION_RIGHT, value > 0)
            return
        if not self.left_stick_enabled:
            return
        if code == ABS_Y:
            self._set_direction_state(ACTION_UP, value <= -AXIS_DEADZONE)
            self._set_direction_state(ACTION_DOWN, value >= AXIS_DEADZONE)
            return
        if code == ABS_X:
            self._set_direction_state(ACTION_LEFT, value <= -AXIS_DEADZONE)
            self._set_direction_state(ACTION_RIGHT, value >= AXIS_DEADZONE)
            return

    def _set_direction_state(self, action: str, pressed: bool) -> None:
        with self._lock:
            was_pressed = action in self._pressed_actions
            if pressed and not was_pressed:
                self._pressed_actions.add(action)
                self._dispatch(action)
                GLib.idle_add(self._start_repeat, action)
            elif not pressed and was_pressed:
                self._pressed_actions.discard(action)
                if self._repeat_action == action:
                    GLib.idle_add(self._cancel_repeat)

    def _start_repeat(self, action: str) -> bool:
        self._cancel_repeat()
        with self._lock:
            if action not in self._pressed_actions:
                return False
        self._repeat_action = action

        def do_first_repeat():
            self._repeat_source_id = None
            with self._lock:
                if self._repeat_action != action or action not in self._pressed_actions:
                    return False
            self._dispatch(action)
            self._repeat_source_id = GLib.timeout_add(REPEAT_INTERVAL, do_repeat)
            return False

        def do_repeat():
            with self._lock:
                if self._repeat_action != action or action not in self._pressed_actions:
                    self._repeat_source_id = None
                    return False
            self._dispatch(action)
            return True

        self._repeat_source_id = GLib.timeout_add(REPEAT_INITIAL_DELAY, do_first_repeat)
        return False

    def _cancel_repeat(self) -> bool:
        if self._repeat_source_id is not None:
            GLib.source_remove(self._repeat_source_id)
            self._repeat_source_id = None
        self._repeat_action = None
        return False
