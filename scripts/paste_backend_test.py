#!/usr/bin/env python3
"""Exercise literal typing, paste, and cleanup through public Wayland MCP paths.

This harness constructs a private fake D-Bus portal, Klipper clipboard, and
keyboard/layout model. It never opens a GUI or connects to a desktop session.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any

INITIAL_FIELD = "LEFT_OLD_RIGHT"
INITIAL_CLIPBOARD = "PREVIOUS_CLIPBOARD"
TEST_TEXT = "LITERAL_λ!"
USER_CLIPBOARD = "NEW_USER_CLIPBOARD"
PORTAL_SERVICE = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
REMOTE_IFACE = "org.freedesktop.portal.RemoteDesktop"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"
KLIPPER_SERVICE = "org.kde.klipper"
KLIPPER_PATH = "/klipper"
KLIPPER_IFACE = "org.kde.klipper.klipper"
CONTROL_SERVICE = "org.computeruse.PrivateFixture"
CONTROL_PATH = "/org/computeruse/PrivateFixture"
CONTROL_IFACE = "org.computeruse.PrivateFixture"
WINDOW_SERVICE = "dev.avifenesh.ComputerUseLinux.WindowControl"
WINDOW_PATH = "/dev/avifenesh/ComputerUseLinux/WindowControl"
TARGET_WINDOW = 1001
OTHER_WINDOW = 1002
OTHER_FIELD = "OTHER_ORIGINAL"
# Targeted GNOME scenarios whose portal Start grants after moving focus away.
TARGETED_GRANT_SCENARIOS = ("gnome-portal-focus-after-grant", "gnome-cancel-focus-after-grant")
# Calls cancelled while they list the windows to focus their target again after
# a portal request. The fixture refuses pointer devices, so the click's request
# fails; the target is focused again then too.
CANCEL_REFOCUS_CALLS = {
    "cancel-refocus-paste": ("type_text", {"text": TEST_TEXT}),
    "gnome-cancel-refocus-type": ("type_text", {"text": TEST_TEXT}),
    "gnome-cancel-refocus-key": ("press_key", {"key": "Return"}),
    "gnome-cancel-refocus-click": ("click", {"x": 5, "y": 5}),
}
# Calls whose key or button fails while held, and whose release then fails too,
# so nothing confirms that it is up. "held" scenarios also refuse to close the
# session. In "closed" ones the close works, but does not release what is held.
FAILED_RELEASE_CALLS = {
    f"{desktop}{outcome}-{name}": call
    for outcome in ("held", "closed")
    for desktop, name, call in (
        ("", "paste", ("type_text", {"text": TEST_TEXT})),
        ("gnome-", "chord", ("press_key", {"key": "ctrl+a"})),
        ("gnome-", "drag", ("drag", {"start_x": 5, "start_y": 5, "end_x": 50, "end_y": 50})),
    )
}
HELD_WARNING = "a key or button may still be held down"
# KDE pastes through a portal that answers each key a second late, that never
# answers a key, and whose session has ended.
PORTAL_FAULTS = ("slow-paste", "frozen-paste", "ended-paste")
# Between the server's limits for its clipboard checks after and before Control.
SLOW_KLIPPER_MS = 350
KDE_BACKEND = "org.freedesktop.impl.portal.desktop.kde"
# How many calls KDE's portal backend answers itself. The portal answers every key,
# also when the backend is frozen before the paste or during it. In "other-backend",
# KDE's backend runs too, but another one serves the session. In the other KDE
# scenarios no KDE backend runs.
BACKEND_ANSWERS = {"paste": 2, "backend-frozen": 0, "backend-freezes": 1, "backend-restarts": 4}
# These paste twice.
TWO_PASTES = ("backend-restarts", "other-backend")
SLOW_REPLY_MS = 1000
# A key that is down for less than this does not repeat on KDE by default.
REPEAT_DELAY_SECONDS = 0.6
DRAG_SCENARIOS = ("gnome-held-drag", "gnome-closed-drag")
GRANT_FOCUS_SCENARIOS = TARGETED_GRANT_SCENARIOS + tuple(CANCEL_REFOCUS_CALLS)
# Directories that the server may append to its PATH.
SYSTEM_COMMAND_DIRECTORIES = ("/run/current-system/sw/bin", "/usr/local/bin", "/usr/bin", "/bin")
GNOME_SCENARIOS = ("gnome-portal-with-raw", "gnome-forced-raw", "gnome-cancel-start", "gnome-start-hangs", "gnome-no-literal-backend", "gnome-cancel-raw-probe", "gnome-late-chord", "gnome-slow-type") + tuple(name for name in GRANT_FOCUS_SCENARIOS if name.startswith("gnome-")) + tuple(name for name in FAILED_RELEASE_CALLS if name.startswith("gnome-"))
# Scenarios that register the constructed window-control service.
WINDOW_SCENARIOS = ("wtype-after-portal-denial", "targeted-no-screenshot", "targeted-copy-before-paste", "targeted-slow-clipboard-check") + GRANT_FOCUS_SCENARIOS + DRAG_SCENARIOS

children: list[subprocess.Popen[bytes]] = []
log_handles: list[Any] = []


def become_subreaper() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def child_env(root: Path, *, bus_address: str = "", backend_path: str = "") -> dict[str, str]:
    env = {
        "PATH": f"{root / 'bin'}:/usr/bin:/bin",
        "HOME": os.path.expanduser("~"),
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_RUNTIME_DIR": str(root / "runtime"),
        "TMPDIR": str(root / "tmp"),
        "XDG_CURRENT_DESKTOP": "KDE",
        "XDG_SESSION_TYPE": "wayland",
        "DESKTOP_SESSION": "KDE",
        "XDG_SESSION_DESKTOP": "KDE",
        "DISPLAY": ":98765",
        "XAUTHORITY": str(root / "runtime" / "no-host-xauthority"),
        "HYPRLAND_INSTANCE_SIGNATURE": "private-fixture-no-hyprland",
        "WAYLAND_DISPLAY": "fixture-wayland-does-not-exist",
        "COMPUTER_USE_LINUX_FORCE_PORTAL_KEYBOARD": "1",
        "CU_DISABLE_ABS_POINTER": "1",
        "YDOTOOL_SOCKET": str(root / "runtime" / "no-ydotool.sock"),
        "PASTE_FIXTURE_SCENARIO": os.environ.get("PASTE_FIXTURE_SCENARIO", "paste"),
    }
    if env["PASTE_FIXTURE_SCENARIO"] in ("targeted-no-screenshot", *DRAG_SCENARIOS):
        env["COMPUTER_USE_LINUX_SCREENSHOT_BACKEND"] = "portal"
    if bus_address:
        env["DBUS_SESSION_BUS_ADDRESS"] = bus_address
    if backend_path:
        env["PASTE_FIXTURE_STATE"] = backend_path
    if env["PASTE_FIXTURE_SCENARIO"] in GNOME_SCENARIOS:
        env.update({
            "XDG_CURRENT_DESKTOP": "GNOME",
            "DESKTOP_SESSION": "gnome",
            "XDG_SESSION_DESKTOP": "gnome",
            "YDOTOOL_SOCKET": str(root / "runtime" / "raw.sock"),
            "PASTE_FIXTURE_ROOT": str(root),
            "PASTE_FIXTURE_RAW_TRACE": str(root / "raw-cli.jsonl"),
        })
        if env["PASTE_FIXTURE_SCENARIO"] in (*CANCEL_REFOCUS_CALLS, *FAILED_RELEASE_CALLS, "gnome-late-chord"):
            env["COMPUTER_USE_LINUX_FORCE_PORTAL_POINTER"] = "1"
        else:
            env.pop("COMPUTER_USE_LINUX_FORCE_PORTAL_KEYBOARD")
        if env["PASTE_FIXTURE_SCENARIO"] in ("gnome-forced-raw", "gnome-cancel-raw-probe"):
            env["COMPUTER_USE_LINUX_FORCE_YDOTOOL_KEYBOARD"] = "1"
    if env["PASTE_FIXTURE_SCENARIO"] == "wtype-after-portal-denial":
        env.update({
            "XDG_CURRENT_DESKTOP": "sway",
            "DESKTOP_SESSION": "sway",
            "XDG_SESSION_DESKTOP": "sway",
            "PASTE_FIXTURE_ROOT": str(root),
        })
        env.pop("COMPUTER_USE_LINUX_FORCE_PORTAL_KEYBOARD")
    return env


def blank_png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\x80" * (3 * width)) * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def private_bus_config(root: Path) -> Path:
    path = root / "config" / "dbus" / "session.conf"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    services = ""
    if os.environ.get("PASTE_FIXTURE_SCENARIO") in DRAG_SCENARIOS:
        # A capture asks the bus to start the portal, which already runs here.
        (path.parent / f"{PORTAL_SERVICE}.service").write_text(
            f"[D-BUS Service]\nName={PORTAL_SERVICE}\nExec=/bin/false\n", encoding="utf-8")
        services = f"<servicedir>{path.parent}</servicedir>"
    path.write_text(
        f"""<busconfig>
  <type>session</type>
  <listen>unix:path={root / 'runtime' / 'bus'}</listen>
  <auth>EXTERNAL</auth>
  {services}
  <policy context="default">
    <allow send_destination="*"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
""",
        encoding="utf-8",
    )
    return path


def install_ydotool_deny_shim(root: Path) -> None:
    path = root / "bin" / "ydotool"
    path.write_text(
        "#!/bin/sh\nprintf '%s\\n' 'ydotool forbidden by synthetic fixture' >&2\nexit 125\n",
        encoding="utf-8",
    )
    path.chmod(0o700)


def install_supported_raw_shim(root: Path) -> None:
    path = root / "bin" / "ydotool"
    path.write_text('''#!/usr/bin/python3
import json
import os
from pathlib import Path
import socket
import sys
import time
args = sys.argv[1:]
if args and args[0] in ('help', '--help'):
    print('Usage: ydotool <cmd> <args>\\nAvailable commands:\\n  click\\n  mousemove\\n  type\\n  key\\n  debug')
    sys.exit(0)
root = Path(os.environ['PASTE_FIXTURE_ROOT']).resolve(strict=True)
endpoint = Path(os.environ['YDOTOOL_SOCKET']).resolve(strict=True)
if not endpoint.is_relative_to(root) or not endpoint.is_socket():
    sys.exit(125)
probe = 'XDG_RUNTIME_DIR' not in os.environ
event = {'event': 'raw_cli', 'argv': args, 'probe': probe, 'socket': str(endpoint)}
delayed_probe = probe and args == ['mousemove', '--absolute', '--', '0', '0'] and os.environ.get('PASTE_FIXTURE_SCENARIO') == 'gnome-cancel-raw-probe'
if delayed_probe:
    event['delayed_reply'] = True
if probe:
    if not args or args[0] not in ('mousemove', 'click', 'key', 'type'):
        sys.exit(125)
elif args == ['type', '--file', '-'] and endpoint == root / 'runtime' / 'raw.sock':
    event['text'] = sys.stdin.read()
    # This is a fixture record, never a native input_event payload. The
    # receiver belongs to this test and has no connection to an input device.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
        sender.connect(str(endpoint))
        sender.send(json.dumps(event, ensure_ascii=False).encode('utf-8'))
else:
    sys.exit(125)
with open(os.environ['PASTE_FIXTURE_RAW_TRACE'], 'a', encoding='utf-8') as trace:
    trace.write(json.dumps(event, ensure_ascii=False) + '\\n')
if delayed_probe:
    time.sleep(.35)
''', encoding="utf-8")
    path.chmod(0o700)


def install_recording_wtype_shim(root: Path) -> None:
    path = root / "bin" / "wtype"
    path.write_text('''#!/usr/bin/python3
import dbus
import os
from pathlib import Path
import sys
root = Path(os.environ['PASTE_FIXTURE_ROOT']).resolve(strict=True)
if sys.argv[1:] != ['-'] or os.environ['DBUS_SESSION_BUS_ADDRESS'] != f'unix:path={root / "runtime" / "bus"}':
    sys.exit(125)
text = sys.stdin.read()
bus = dbus.SessionBus()
control = dbus.Interface(bus.get_object('org.computeruse.PrivateFixture', '/org/computeruse/PrivateFixture'), 'org.computeruse.PrivateFixture')
control.RecordWtype(text)
''', encoding="utf-8")
    path.chmod(0o700)


def start_child(root: Path, name: str, argv: list[str], env: dict[str, str], **kwargs: Any) -> subprocess.Popen[bytes]:
    logs = root / "logs"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = (logs / f"{name}.log").open("ab", buffering=0)
    log_handles.append(handle)
    proc = subprocess.Popen(
        argv,
        env=env,
        stdin=kwargs.pop("stdin", subprocess.DEVNULL),
        stdout=kwargs.pop("stdout", handle),
        stderr=kwargs.pop("stderr", handle),
        close_fds=True,
        start_new_session=True,
        **kwargs,
    )
    children.append(proc)
    return proc


def wait_until(description: str, predicate: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        for proc in children:
            if proc.poll() is not None:
                raise RuntimeError(f"{description}: child PID {proc.pid} exited with {proc.returncode}")
        time.sleep(0.025)
    raise TimeoutError(f"timed out waiting for {description}")


def dbus_name_path(sender: str) -> str:
    return sender.lstrip(":").replace(".", "_")


def make_request_path(sender: str, token: str) -> str:
    return f"/org/freedesktop/portal/desktop/request/{dbus_name_path(sender)}/{token}"


def make_session_path(sender: str, token: str) -> str:
    return f"/org/freedesktop/portal/desktop/session/{dbus_name_path(sender)}/{token}"


class FixtureState:
    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.field = INITIAL_FIELD
        self.selection = [5, 8]
        self.clipboard = INITIAL_CLIPBOARD
        self.held: set[str] = set()
        self.trace: list[dict[str, Any]] = []
        self.sessions: set[str] = set()
        # Those of a KDE portal backend that has restarted.
        self.lost_sessions: set[str] = set()
        self.focused_window = (
            OTHER_WINDOW
            if os.environ.get("PASTE_FIXTURE_SCENARIO") in ("wtype-after-portal-denial", "targeted-no-screenshot", "targeted-copy-before-paste", "targeted-slow-clipboard-check")
            else TARGET_WINDOW
        )
        self.other_field = OTHER_FIELD
        self.other_selection = [0, len(OTHER_FIELD)]
        self.save()

    def save(self) -> None:
        atomic_json(
            self.state_path,
            {
                "fixture_kind": "constructed_fake_portal_klipper_layout",
                "field": self.field,
                "selection": self.selection,
                "clipboard": self.clipboard,
                "held_keys": sorted(self.held),
                "trace": self.trace,
                "sessions": sorted(self.sessions),
                "focused_window": self.focused_window,
                "other_field": self.other_field,
            },
        )

    def clipboard_get(self) -> str:
        self.trace.append({"event": "clipboard_get", "value": self.clipboard})
        self.save()
        return self.clipboard

    def clipboard_set(self, value: str) -> None:
        self.clipboard = value
        self.trace.append({"event": "clipboard_set", "value": value, "held_keys": sorted(self.held)})
        self.save()

    @staticmethod
    def _key_identity(route: str, code: int) -> str:
        return f"{route}:{code}"

    def _is_control_held(self) -> bool:
        return "keycode:29" in self.held or "keysym:65507" in self.held

    def _is_shift_held(self) -> bool:
        return "keycode:42" in self.held or "keysym:65505" in self.held

    def _replace_selection_from_clipboard(self) -> None:
        if self.focused_window == TARGET_WINDOW:
            start, end = self.selection
            self.field = self.field[:start] + self.clipboard + self.field[end:]
            caret = start + len(self.clipboard)
            self.selection = [caret, caret]
        elif self.focused_window == OTHER_WINDOW:
            start, end = self.other_selection
            self.other_field = self.other_field[:start] + self.clipboard + self.other_field[end:]
            caret = start + len(self.clipboard)
            self.other_selection = [caret, caret]
        else:
            raise AssertionError("paste has no constructed focused field")
        self.trace.append({"event": "semantic_paste", "text": self.clipboard, "window_id": self.focused_window})
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "clipboard-changed":
            self.clipboard = USER_CLIPBOARD
            self.trace.append({"event": "external_clipboard_change", "value": USER_CLIPBOARD})

    def keyboard_event(self, route: str, code: int, state: int) -> None:
        identity = self._key_identity(route, code)
        pressed = int(state) == 1
        if pressed:
            self.held.add(identity)
        else:
            self.held.discard(identity)
        event = {"event": "key", "route": route, "code": int(code), "state": int(state), "held": sorted(self.held), "window_id": self.focused_window, "time": time.monotonic()}
        if route == "keycode":
            event["layout_symbol"] = {29: "Control_L", 42: "Shift_L", 47: "k"}.get(int(code), "other")
        self.trace.append(event)

        if pressed and route == "keysym":
            control = self._is_control_held()
            shift = self._is_shift_held()
            # The fixture models logical XKB symbols separately from physical
            # evdev positions: Control+v, Control+Shift+v, and Shift+Insert
            # mean paste; physical evdev 47 maps to Programmer Dvorak's k.
            if (code == 118 and control) or (code == 65379 and shift):
                self._replace_selection_from_clipboard()
            elif not control and not shift and os.environ.get("PASTE_FIXTURE_SCENARIO") in GNOME_SCENARIOS:
                # The tested repertoire uses Latin-1, Greek lambda's legacy
                # X11 keysym, or the direct Unicode keysym encoding.
                character = None
                if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
                    character = chr(code)
                elif code == 0x07EB:
                    character = "λ"
                elif code & 0xFF000000 == 0x01000000:
                    character = chr(code & 0x00FFFFFF)
                if character is not None:
                    if self.focused_window == OTHER_WINDOW:
                        start, end = self.other_selection
                        self.other_field = self.other_field[:start] + character + self.other_field[end:]
                        caret = start + len(character)
                        self.other_selection = [caret, caret]
                    else:
                        start, end = self.selection
                        self.field = self.field[:start] + character + self.field[end:]
                        caret = start + len(character)
                        self.selection = [caret, caret]
                    self.trace.append({"event": "literal_keysym", "text": character, "window_id": self.focused_window})
        self.save()


class ResponseObject:
    def __init__(self, bus_name: Any, path: str, retained: dict[str, Any]) -> None:
        import dbus.service

        self.obj = _RequestObject(bus_name, path)
        retained[path] = self.obj


import dbus
import dbus.lowlevel
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib


class _RequestObject(dbus.service.Object):
    def __init__(self, bus_name: Any, path: str) -> None:
        super().__init__(bus_name, path)

    @dbus.service.signal(REQUEST_IFACE, signature="ua{sv}")
    def Response(self, response_code: int, results: dict[str, Any]) -> None:
        pass


class _SessionObject(dbus.service.Object):
    def __init__(self, bus_name: Any, path: str, state: FixtureState) -> None:
        super().__init__(bus_name, path)
        self.state = state
        self.path = path

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface: str, name: str) -> dbus.UInt32:
        """A property of the KDE portal backend's object for the session."""
        self.state.trace.append({"event": "session_read", "name": f"{interface}.{name}"})
        self.state.save()
        return dbus.UInt32(0)

    @dbus.service.method(SESSION_IFACE, in_signature="", out_signature="", async_callbacks=("reply", "error"))
    def Close(self, reply: Any, error: Any) -> None:
        scenario = os.environ.get("PASTE_FIXTURE_SCENARIO", "")
        if scenario in FAILED_RELEASE_CALLS and "held-" in scenario:
            self.state.trace.append({"event": "session_close_refused", "path": self.path})
            self.state.save()
            error(dbus.exceptions.DBusException("constructed close failure"))
            return
        if scenario == "ended-paste":
            error(dbus.exceptions.DBusException("no such session", name="org.freedesktop.DBus.Error.UnknownObject"))
            return
        def close() -> bool:
            # As on KDE while another session is open, what is down stays down.
            self.state.sessions.discard(self.path)
            self.state.trace.append({"event": "session_close", "path": self.path})
            self.state.save()
            reply()
            return GLib.SOURCE_REMOVE
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "release-delayed":
            GLib.timeout_add(800, close)
        else:
            close()


class _OtherBackend:
    """KDE's portal backend while another one serves the session. It has no object
    for the session, answers no other question, and leaves during the first paste."""

    def __init__(self, state: FixtureState) -> None:
        self.state = state
        self.bus = dbus.bus.BusConnection(os.environ["DBUS_SESSION_BUS_ADDRESS"])
        self.bus.request_name(KDE_BACKEND, dbus.bus.NAME_FLAG_DO_NOT_QUEUE)
        self.bus.add_message_filter(self._answer)

    def _answer(self, bus: Any, message: Any) -> int:
        if message.get_member() != "Get":
            return dbus.lowlevel.HANDLER_RESULT_NOT_YET_HANDLED
        of_session = message.get_path() != PORTAL_PATH
        self.state.trace.append({"event": "session_read" if of_session else "backend_read"})
        self.state.save()
        if of_session:
            name = "org.freedesktop.DBus.Error.UnknownObject"
            bus.send_message(dbus.lowlevel.ErrorMessage(message, name, "No such object path"))
        return dbus.lowlevel.HANDLER_RESULT_HANDLED

    def leave(self) -> None:
        if self.bus is not None:
            self.bus.close()
            self.bus = None
            self.state.trace.append({"event": "backend_exit"})
            self.state.save()


class _PortalObject(dbus.service.Object):
    def __init__(self, bus_name: Any, state: FixtureState, retained: dict[str, Any]) -> None:
        super().__init__(bus_name, PORTAL_PATH)
        self.bus_name = bus_name
        self.state = state
        self.retained = retained
        self.sessions: dict[str, _SessionObject] = {}
        self.other_backend = _OtherBackend(state) if os.environ.get("PASTE_FIXTURE_SCENARIO") == "other-backend" else None

    def _response(self, sender: str, options: dict[str, Any]) -> str:
        token = str(options["handle_token"])
        path = make_request_path(sender, token)
        obj = ResponseObject(self.bus_name, path, self.retained).obj
        return path

    def _schedule_response(self, path: str, results: dict[str, Any], delay_ms: int = 5, trace_event: str | None = None, response_code: int = 0) -> None:
        def emit() -> bool:
            obj = self.retained.get(path)
            if obj is not None:
                if trace_event:
                    self.state.trace.append({"event": trace_event})
                    self.state.save()
                obj.Response(dbus.UInt32(response_code), results)
            GLib.timeout_add(1000, lambda: self.retained.pop(path, None) is not None and False)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(delay_ms, emit)

    def _validate_session(self, session: str) -> None:
        if str(session) not in self.sessions:
            raise dbus.exceptions.DBusException(f"unknown fixture session {session}")

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v", async_callbacks=("reply", "error"))
    def Get(self, interface: str, name: str, reply: Any, error: Any) -> None:
        """A property of the KDE portal backend, which shares this object."""
        self.state.trace.append({"event": "backend_read", "name": f"{interface}.{name}"})
        self.state.save()
        reads = sum(event["event"] == "backend_read" for event in self.state.trace)
        if reads <= BACKEND_ANSWERS[os.environ["PASTE_FIXTURE_SCENARIO"]]:
            reply(dbus.UInt32(3))
        if os.environ["PASTE_FIXTURE_SCENARIO"] == "backend-restarts" and reads == 2:
            GLib.idle_add(self._restart_backend)

    def _restart_backend(self) -> bool:
        """The portal keeps the sessions that the old backend had, and still accepts their input."""
        self.state.lost_sessions = set(self.sessions)
        bus = self.bus_name.get_bus()
        bus.release_name(KDE_BACKEND)
        bus.request_name(KDE_BACKEND, dbus.bus.NAME_FLAG_DO_NOT_QUEUE)
        self.state.trace.append({"event": "backend_restart"})
        self.state.save()
        return GLib.SOURCE_REMOVE

    @dbus.service.method("org.freedesktop.portal.Screenshot", in_signature="sa{sv}", out_signature="o", sender_keyword="sender")
    def Screenshot(self, parent_window: str, options: dict[str, Any], sender: str) -> dbus.ObjectPath:
        request = self._response(sender, options)
        self.state.trace.append({"event": "Screenshot", "parent_window": str(parent_window)})
        self.state.save()
        if os.environ.get("PASTE_FIXTURE_SCENARIO") in DRAG_SCENARIOS:
            # A drag maps its points through the size of the last capture.
            image = self.state.state_path.with_name("capture.png")
            image.write_bytes(blank_png(200, 100))
            self._schedule_response(request, dbus.Dictionary({"uri": dbus.String(image.as_uri(), variant_level=1)}, signature="sv"))
            return dbus.ObjectPath(request)
        self._schedule_response(request, dbus.Dictionary({}, signature="sv"), response_code=1)
        return dbus.ObjectPath(request)

    @dbus.service.method(REMOTE_IFACE, in_signature="a{sv}", out_signature="o", sender_keyword="sender")
    def CreateSession(self, options: dict[str, Any], sender: str) -> dbus.ObjectPath:
        request = self._response(sender, options)
        session_token = str(options["session_handle_token"])
        session_path = make_session_path(sender, session_token)
        self.sessions[session_path] = _SessionObject(self.bus_name, session_path, self.state)
        self.state.sessions.add(session_path)
        self.state.trace.append({"event": "CreateSession", "sender": sender, "request": request, "session": session_path})
        self.state.save()
        self._schedule_response(
            request,
            dbus.Dictionary(
                {"session_handle": dbus.String(session_path, variant_level=1)},
                signature="sv",
            ),
        )
        return dbus.ObjectPath(request)

    @dbus.service.method(REMOTE_IFACE, in_signature="oa{sv}", out_signature="o", sender_keyword="sender")
    def SelectDevices(self, session: str, options: dict[str, Any], sender: str) -> dbus.ObjectPath:
        self._validate_session(session)
        types = 2 if os.environ.get("PASTE_FIXTURE_SCENARIO") in DRAG_SCENARIOS else 1
        if int(options.get("types", 0)) != types:
            raise dbus.exceptions.DBusException(f"fixture expected device type {types}")
        request = self._response(sender, options)
        self.state.trace.append({"event": "SelectDevices", "sender": sender, "session": str(session), "types": types, "request": request})
        self.state.save()
        self._schedule_response(request, dbus.Dictionary({}, signature="sv"))
        return dbus.ObjectPath(request)

    @dbus.service.method("org.freedesktop.portal.ScreenCast", in_signature="oa{sv}", out_signature="o", sender_keyword="sender")
    def SelectSources(self, session: str, options: dict[str, Any], sender: str) -> dbus.ObjectPath:
        self._validate_session(session)
        request = self._response(sender, options)
        self._schedule_response(request, dbus.Dictionary({}, signature="sv"))
        return dbus.ObjectPath(request)

    @dbus.service.method(REMOTE_IFACE, in_signature="osa{sv}", out_signature="o", sender_keyword="sender")
    def Start(self, session: str, parent_window: str, options: dict[str, Any], sender: str) -> dbus.ObjectPath:
        self._validate_session(session)
        request = self._response(sender, options)
        self.state.trace.append({"event": "Start", "sender": sender, "session": str(session), "parent_window": str(parent_window), "request": request})
        self.state.save()
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "wtype-after-portal-denial":
            self.state.focused_window = OTHER_WINDOW
            self.state.trace.append({"event": "portal_focus_change", "focused_window": OTHER_WINDOW})
            self.state.save()
            self._schedule_response(request, dbus.Dictionary({}, signature="sv"), delay_ms=50, trace_event="StartDenied", response_code=2)
            return dbus.ObjectPath(request)
        if os.environ.get("PASTE_FIXTURE_SCENARIO") in GRANT_FOCUS_SCENARIOS:
            # The consent dialog takes focus and the user grants access.
            self.state.focused_window = OTHER_WINDOW
            self.state.trace.append({"event": "portal_focus_change", "focused_window": OTHER_WINDOW})
            self.state.save()
            self._schedule_response(
                request,
                dbus.Dictionary({"devices": dbus.UInt32(1, variant_level=1)}, signature="sv"),
                delay_ms=50,
                trace_event="StartResponse",
            )
            return dbus.ObjectPath(request)
        if os.environ.get("PASTE_FIXTURE_SCENARIO") in DRAG_SCENARIOS:
            stream = dbus.Struct((dbus.UInt32(7), dbus.Dictionary({
                "position": dbus.Struct((0, 0), signature="ii", variant_level=1),
                "size": dbus.Struct((200, 100), signature="ii", variant_level=1),
            }, signature="sv")), signature="ua{sv}")
            self._schedule_response(request, dbus.Dictionary({
                "devices": dbus.UInt32(2, variant_level=1),
                "streams": dbus.Array([stream], signature="(ua{sv})", variant_level=1),
            }, signature="sv"))
            return dbus.ObjectPath(request)
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "gnome-start-hangs":
            starts = sum(event["event"] == "Start" for event in self.state.trace)
            if starts == 1:
                return dbus.ObjectPath(request)
        self._schedule_response(
            request,
            dbus.Dictionary({"devices": dbus.UInt32(1, variant_level=1)}, signature="sv"),
            delay_ms={"gnome-cancel-start": 500, "gnome-late-chord": 58_000}.get(os.environ.get("PASTE_FIXTURE_SCENARIO"), 5),
            trace_event="StartResponse" if os.environ.get("PASTE_FIXTURE_SCENARIO") == "gnome-cancel-start" else None,
        )
        return dbus.ObjectPath(request)

    @dbus.service.method(REMOTE_IFACE, in_signature="oa{sv}iu", out_signature="", async_callbacks=("reply", "error"))
    def NotifyKeyboardKeysym(self, session: str, options: dict[str, Any], keysym: int, state: int, reply: Any, error: Any) -> None:
        self._validate_session(session)
        scenario = os.environ.get("PASTE_FIXTURE_SCENARIO")
        if scenario == "release-delayed" and int(keysym) == 118 and int(state) == 0:
            def release() -> bool:
                self.state.keyboard_event("keysym", int(keysym), int(state))
                reply()
                return GLib.SOURCE_REMOVE
            GLib.timeout_add(1700, release)
            return
        if scenario in FAILED_RELEASE_CALLS and int(state) == 0:
            self.state.trace.append({"event": "release_refused", "code": int(keysym)})
            self.state.save()
            error(dbus.exceptions.DBusException("constructed release failure"))
            return
        if scenario == "ended-paste":
            self.state.trace.append({"event": "key_refused", "code": int(keysym), "state": int(state)})
            self.state.save()
            error(dbus.exceptions.DBusException("Invalid session", name="org.freedesktop.DBus.Error.AccessDenied"))
            return
        if str(session) in self.state.lost_sessions:
            self.state.trace.append({"event": "key_lost", "code": int(keysym), "state": int(state)})
            self.state.save()
            reply()
            return
        self.state.keyboard_event("keysym", int(keysym), int(state))
        if self.other_backend is not None and int(state) == 1:
            self.other_backend.leave()
        if scenario == "slow-paste" or scenario == "gnome-slow-type" and (int(keysym), int(state)) == (ord(TEST_TEXT[0]), 1):
            GLib.timeout_add(SLOW_REPLY_MS, lambda: (reply(), GLib.SOURCE_REMOVE)[1])
            return
        if scenario == "frozen-paste":
            return
        if scenario in FAILED_RELEASE_CALLS and int(keysym) in (97, 118):
            error(dbus.exceptions.DBusException("constructed failure with keys held"))
        elif scenario in ("portal-error", "release-delayed") and int(keysym) == 118 and int(state) == 1:
            error(dbus.exceptions.DBusException("constructed failure after paste submission"))
        elif scenario in ("cancel-dispatched", "gnome-late-chord") and int(keysym) == 65507 and int(state) == 1:
            GLib.timeout_add(2700 if scenario == "gnome-late-chord" else 350, lambda: (reply(), GLib.SOURCE_REMOVE)[1])
        else:
            reply()

    @dbus.service.method(REMOTE_IFACE, in_signature="oa{sv}iu", out_signature="")
    def NotifyKeyboardKeycode(self, session: str, options: dict[str, Any], keycode: int, state: int) -> None:
        self._validate_session(session)
        self.state.keyboard_event("keycode", int(keycode), int(state))

    @dbus.service.method(REMOTE_IFACE, in_signature="oa{sv}udd", out_signature="")
    def NotifyPointerMotionAbsolute(self, session: str, options: dict[str, Any], stream: int, x: float, y: float) -> None:
        self._validate_session(session)
        self.state.trace.append({"event": "motion", "stream": int(stream), "x": float(x), "y": float(y)})
        self.state.save()
        if self.state.held:
            raise dbus.exceptions.DBusException("constructed failure with the button held")

    @dbus.service.method(REMOTE_IFACE, in_signature="oa{sv}iu", out_signature="")
    def NotifyPointerButton(self, session: str, options: dict[str, Any], button: int, state: int) -> None:
        self._validate_session(session)
        if int(state) == 0:
            self.state.trace.append({"event": "release_refused", "code": int(button)})
            self.state.save()
            raise dbus.exceptions.DBusException("constructed release failure")
        self.state.held.add(f"button:{int(button)}")
        self.state.trace.append({"event": "button", "code": int(button), "state": int(state)})
        self.state.save()


class _KlipperObject(dbus.service.Object):
    def __init__(self, bus_name: Any, state: FixtureState) -> None:
        super().__init__(bus_name, KLIPPER_PATH)
        self.state = state

    @dbus.service.method(KLIPPER_IFACE, in_signature="", out_signature="s", async_callbacks=("reply", "error"))
    def getClipboardContents(self, reply: Any, error: Any) -> None:
        value = self.state.clipboard_get()
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "slow-klipper-paste":
            GLib.timeout_add(SLOW_KLIPPER_MS, lambda: (reply(value), GLib.SOURCE_REMOVE)[1])
            return
        held = any(event["event"] == "clipboard_read_held" for event in self.state.trace)
        if os.environ.get("PASTE_FIXTURE_SCENARIO") != "targeted-slow-clipboard-check" or value != TEST_TEXT or held:
            reply(value)
            return

        # The first read of the text is the check before the paste. The user
        # changes windows while Klipper takes its time to answer.
        def change_window() -> bool:
            self.state.focused_window = OTHER_WINDOW
            self.state.trace.append({"event": "user_focus_change", "focused_window": OTHER_WINDOW})
            self.state.save()
            return GLib.SOURCE_REMOVE
        self.state.trace.append({"event": "clipboard_read_held"})
        self.state.save()
        GLib.timeout_add(200, change_window)
        GLib.timeout_add(1500, lambda: (reply(value), GLib.SOURCE_REMOVE)[1])

    @dbus.service.method(KLIPPER_IFACE, in_signature="s", out_signature="", async_callbacks=("reply", "error"))
    def setClipboardContents(self, text: str, reply: Any, error: Any) -> None:
        self.state.clipboard_set(str(text))
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "cancel-prepared" and str(text) == TEST_TEXT:
            # Klipper has accepted the text, but its reply is still pending.
            # The caller can cancel here without racing a completed shortcut.
            GLib.timeout_add(350, lambda: (reply(), GLib.SOURCE_REMOVE)[1])
        elif os.environ.get("PASTE_FIXTURE_SCENARIO") == "write-error" and str(text) == TEST_TEXT:
            error(dbus.exceptions.DBusException("constructed error after clipboard mutation", name="org.computeruse.PrivateFixture.WriteFailed"))
        else:
            reply()


class _FixtureControlObject(dbus.service.Object):
    def __init__(self, bus_name: Any, state: FixtureState) -> None:
        super().__init__(bus_name, CONTROL_PATH)
        self.state = state

    @dbus.service.method(CONTROL_IFACE, in_signature="", out_signature="s")
    def GetField(self) -> str:
        return self.state.field

    @dbus.service.method(CONTROL_IFACE, in_signature="", out_signature="s")
    def GetClipboard(self) -> str:
        return self.state.clipboard

    @dbus.service.method(CONTROL_IFACE, in_signature="", out_signature="as")
    def GetHeldKeys(self) -> list[str]:
        return sorted(self.state.held)

    @dbus.service.method(CONTROL_IFACE, in_signature="", out_signature="as")
    def GetTrace(self) -> list[str]:
        return [json.dumps(event, ensure_ascii=False, sort_keys=True) for event in self.state.trace]


    @dbus.service.method(CONTROL_IFACE, in_signature="", out_signature="s")
    def GetWindowState(self) -> str:
        return json.dumps({"focused_window": self.state.focused_window, "other_field": self.state.other_field})

    @dbus.service.method(CONTROL_IFACE, in_signature="s", out_signature="")
    def RecordWtype(self, text: str) -> None:
        destination = self.state.focused_window
        self.state.trace.append({"event": "wtype", "text": str(text), "destination_window": destination})
        if destination == TARGET_WINDOW:
            start, end = self.state.selection
            self.state.field = self.state.field[:start] + str(text) + self.state.field[end:]
        elif destination == OTHER_WINDOW:
            self.state.other_field += str(text)
        else:
            raise dbus.exceptions.DBusException("recording wtype has no constructed destination")
        self.state.save()


class _WindowControlObject(dbus.service.Object):
    def __init__(self, bus_name: Any, state: FixtureState) -> None:
        super().__init__(bus_name, WINDOW_PATH)
        self.state = state

    @dbus.service.method(WINDOW_SERVICE, in_signature="", out_signature="b")
    def Authorize(self) -> bool:
        # The fork's extension backend asks for consent before listing.
        return True

    @dbus.service.method(WINDOW_SERVICE, in_signature="", out_signature="s")
    def GetMonitorLayout(self) -> str:
        if os.environ.get("PASTE_FIXTURE_SCENARIO") not in DRAG_SCENARIOS:
            raise dbus.exceptions.DBusException("no layout", name="org.freedesktop.DBus.Error.UnknownMethod")
        return json.dumps([{"index": 0, "primary": True, "x": 0, "y": 0, "width": 200, "height": 100, "scale": 1.0}])

    @dbus.service.method(WINDOW_SERVICE, in_signature="", out_signature="s", async_callbacks=("reply", "error"))
    def ListWindows(self, reply: Any, error: Any) -> None:
        self.state.trace.append({"event": "ListWindows", "focused_window": self.state.focused_window})
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "targeted-copy-before-paste" and self.state.clipboard == TEST_TEXT:
            # The user copies while the server checks the focus before its paste.
            self.state.clipboard = USER_CLIPBOARD
            self.state.trace.append({"event": "external_clipboard_change", "value": USER_CLIPBOARD})
        events = [event["event"] for event in self.state.trace]
        if os.environ.get("PASTE_FIXTURE_SCENARIO") in CANCEL_REFOCUS_CALLS and "CreateSession" in events and "ListWindowsHeld" not in events:
            # Hold the list so the runner can cancel the call while it waits.
            def delayed() -> bool:
                self.state.trace.append({"event": "ListWindowsReply"})
                self.state.save()
                reply(self._windows())
                return GLib.SOURCE_REMOVE
            self.state.trace.append({"event": "ListWindowsHeld"})
            GLib.timeout_add(2000, delayed)
        else:
            reply(self._windows())
        self.state.save()

    def _windows(self) -> str:
        return json.dumps([
            {"window_id": window, "title": title, "app_id": app_id, "wm_class": None,
             "pid": os.getpid(), "bounds": {"x": 0, "y": 0, "width": 200, "height": 100},
             "workspace": 0, "focused": self.state.focused_window == window,
             "hidden": False, "client_type": "wayland", "backend": "fixture"}
            for window, title, app_id in ((TARGET_WINDOW, "Target field", "fixture-target"), (OTHER_WINDOW, "Other field", "fixture-other"))
        ])

    @dbus.service.method(WINDOW_SERVICE, in_signature="t", out_signature="bs", async_callbacks=("reply", "error"))
    def ActivateWindow(self, window: int, reply: Any, error: Any) -> None:
        if int(window) not in (TARGET_WINDOW, OTHER_WINDOW):
            reply(False, "unknown constructed window")
            return
        self.state.focused_window = int(window)
        self.state.trace.append({"event": "ActivateWindow", "window_id": int(window)})
        self.state.save()
        if os.environ.get("PASTE_FIXTURE_SCENARIO") == "gnome-cancel-focus-after-grant" and any(event["event"] == "StartResponse" for event in self.state.trace):
            # Hold the post-grant focus check open so the runner can cancel
            # the request while it is in progress.
            def delayed() -> bool:
                self.state.trace.append({"event": "ActivateWindowReply", "window_id": int(window)})
                self.state.save()
                reply(True, "activated constructed window")
                return GLib.SOURCE_REMOVE
            GLib.timeout_add(600, delayed)
            return
        reply(True, "activated constructed window")


def backend_main(state_path: Path, ready_path: Path) -> int:
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    names = {
        name: dbus.service.BusName(name, bus=bus, do_not_queue=True)
        for name in (KLIPPER_SERVICE, CONTROL_SERVICE)
    }
    state = FixtureState(state_path)
    retained: dict[str, Any] = {}
    if os.environ.get("PASTE_FIXTURE_SCENARIO") in BACKEND_ANSWERS:
        names[KDE_BACKEND] = dbus.service.BusName(KDE_BACKEND, bus=bus, do_not_queue=True)
    # The bus config has no activation directories, so an omitted portal
    # service is unavailable throughout this scenario.
    if os.environ.get("PASTE_FIXTURE_SCENARIO") != "gnome-no-literal-backend":
        names[PORTAL_SERVICE] = dbus.service.BusName(PORTAL_SERVICE, bus=bus, do_not_queue=True)
        _PortalObject(names[PORTAL_SERVICE], state, retained)
    _KlipperObject(names[KLIPPER_SERVICE], state)
    _FixtureControlObject(names[CONTROL_SERVICE], state)
    if os.environ.get("PASTE_FIXTURE_SCENARIO") in WINDOW_SCENARIOS:
        # Window control belongs to the simulated GNOME Shell bus owner.
        names["org.gnome.Shell"] = dbus.service.BusName("org.gnome.Shell", bus=bus, do_not_queue=True)
        names[WINDOW_SERVICE] = dbus.service.BusName(WINDOW_SERVICE, bus=bus, do_not_queue=True)
        _WindowControlObject(names[WINDOW_SERVICE], state)
    loop = GLib.MainLoop()
    ready_path.write_text("ready\n", encoding="utf-8")
    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    return 0


def inspect_backend(env: dict[str, str]) -> dict[str, Any]:
    import dbus

    bus = dbus.SessionBus()
    obj = bus.get_object(CONTROL_SERVICE, CONTROL_PATH)
    iface = dbus.Interface(obj, CONTROL_IFACE)
    trace = [json.loads(str(line)) for line in iface.GetTrace()]
    snapshot = {
        "portal_owner_present": bool(bus.name_has_owner(PORTAL_SERVICE)),
        "field": str(iface.GetField()),
        "clipboard": str(iface.GetClipboard()),
        "held_keys": [str(key) for key in iface.GetHeldKeys()],
        "trace": trace,
    }
    if os.environ.get("PASTE_FIXTURE_SCENARIO") in WINDOW_SCENARIOS:
        snapshot.update(json.loads(str(iface.GetWindowState())))
    return snapshot


def inspect_fixture_from_runner(root: Path, bus_address: str) -> dict[str, Any]:
    inspector = start_child(
        root,
        "fixture-inspector",
        [sys.executable, str(Path(__file__).resolve()), "--inspect"],
        child_env(root, bus_address=bus_address),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = inspector.communicate(timeout=5)
    if inspector.returncode != 0:
        raise RuntimeError(f"fixture control read failed: {stderr.decode('utf-8', 'replace')}")
    return json.loads(stdout.decode("utf-8"))


class JsonRpcClient:
    def __init__(self, proc: subprocess.Popen[bytes], timeout: float = 25.0) -> None:
        self.proc = proc
        self.timeout = timeout
        self.buffer = bytearray()

    def send(self, value: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(value, ensure_ascii=False).encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def receive(self, expected_id: int) -> dict[str, Any]:
        return self.receive_either(expected_id)

    def receive_either(self, *expected_ids: int) -> dict[str, Any]:
        expected_id = expected_ids[0]
        assert self.proc.stdout is not None
        deadline = time.monotonic() + self.timeout
        fd = self.proc.stdout.fileno()
        while time.monotonic() < deadline:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                raw = bytes(self.buffer[:newline]).strip()
                del self.buffer[: newline + 1]
                if not raw:
                    continue
                message = json.loads(raw.decode("utf-8"))
                if message.get("id") in expected_ids:
                    return message
                continue
            if self.proc.poll() is not None:
                raise RuntimeError(f"MCP server exited with status {self.proc.returncode}")
            remaining = max(0.0, deadline - time.monotonic())
            readable, _, _ = select.select([fd], [], [], min(0.1, remaining))
            if readable:
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise EOFError("MCP server closed stdout")
                self.buffer.extend(chunk)
        raise TimeoutError(f"timed out waiting for MCP JSON-RPC id {expected_id}")

    def rpc(self, request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        response = self.receive(request_id)
        if "error" in response:
            raise RuntimeError(f"MCP {method} failed: {response['error']}")
        return response.get("result", {})


def call_mcp(binary: Path, env: dict[str, str], root: Path) -> dict[str, Any]:
    mcp = start_child(
        root, "mcp-server", [str(binary), "mcp"], env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    client = JsonRpcClient(mcp)
    initialized = client.rpc(
        1,
        "initialize",
        {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "synthetic-paste-route-test", "version": "1"},
        },
    )
    if not initialized.get("protocolVersion"):
        raise RuntimeError("MCP initialize response omitted protocolVersion")
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    if env["PASTE_FIXTURE_SCENARIO"] in ("cancel-prepared", "cancel-dispatched", "gnome-cancel-start", "gnome-start-hangs", "gnome-cancel-raw-probe", "gnome-cancel-focus-after-grant", *CANCEL_REFOCUS_CALLS):
        cancel_tool, arguments = CANCEL_REFOCUS_CALLS.get(env["PASTE_FIXTURE_SCENARIO"], ("type_text", {"text": TEST_TEXT}))
        cancel_arguments: dict[str, Any] = dict(arguments)
        if env["PASTE_FIXTURE_SCENARIO"] in WINDOW_SCENARIOS:
            cancel_arguments["window_id"] = TARGET_WINDOW
        client.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": cancel_tool, "arguments": cancel_arguments}})
        state_path = root / "fixture-state.json"
        if env["PASTE_FIXTURE_SCENARIO"] == "cancel-prepared":
            wait_until("prepared clipboard", lambda: json.loads(state_path.read_text())["clipboard"] == TEST_TEXT)
        elif env["PASTE_FIXTURE_SCENARIO"] in CANCEL_REFOCUS_CALLS:
            wait_until("held window list", lambda: any(event["event"] == "ListWindowsHeld" for event in json.loads(state_path.read_text())["trace"]))
        elif env["PASTE_FIXTURE_SCENARIO"] in ("gnome-cancel-start", "gnome-start-hangs"):
            wait_until("portal Start request", lambda: any(event["event"] == "Start" for event in json.loads(state_path.read_text())["trace"]))
        elif env["PASTE_FIXTURE_SCENARIO"] == "gnome-cancel-raw-probe":
            trace_path = root / "raw-cli.jsonl"
            wait_until("delayed raw capability probe", lambda: trace_path.exists() and any(json.loads(line).get("delayed_reply") for line in trace_path.read_text().splitlines()))
            before_cancel = json.loads(state_path.read_text())
            raw_before = [json.loads(line) for line in trace_path.read_text().splitlines()]
            assert all(event["probe"] for event in raw_before), "raw typing began before the cancellation trigger"
            assert before_cancel["field"] == INITIAL_FIELD and not before_cancel["held_keys"], "input changed before cancellation"
            atomic_json(root / "cancel-observation.json", {
                "probe_before_notification": raw_before[-1],
                "runtime_raw_before_notification": [],
                "field_before_notification": before_cancel["field"],
                "held_keys_before_notification": before_cancel["held_keys"],
            })
        elif env["PASTE_FIXTURE_SCENARIO"] == "gnome-cancel-focus-after-grant":
            def post_grant_activation(state: dict[str, Any]) -> bool:
                events = [event["event"] for event in state["trace"]]
                return "StartResponse" in events and "ActivateWindow" in events[events.index("StartResponse"):]
            wait_until("post-grant target activation", lambda: post_grant_activation(json.loads(state_path.read_text())))
            before_cancel = json.loads(state_path.read_text())
            events = [event["event"] for event in before_cancel["trace"]]
            assert "ActivateWindowReply" not in events, "post-grant focus check finished before the cancellation trigger"
            assert "key" not in events and "literal_keysym" not in events, "portal input began before the cancellation trigger"
            assert before_cancel["field"] == INITIAL_FIELD, "field changed before cancellation"
            atomic_json(root / "cancel-observation.json", {
                "trace_before_notification": events,
                "field_before_notification": before_cancel["field"],
                "held_keys_before_notification": before_cancel["held_keys"],
            })
        else:
            wait_until("keyboard dispatch", lambda: bool(json.loads(state_path.read_text())["held_keys"]))
        if env["PASTE_FIXTURE_SCENARIO"] == "gnome-cancel-start":
            before_cancel = json.loads(state_path.read_text())
            events = [event["event"] for event in before_cancel["trace"]]
            assert "StartResponse" not in events and "key" not in events, "portal input began before the cancellation trigger"
            assert before_cancel["field"] == INITIAL_FIELD, "field changed before cancellation"
            atomic_json(root / "cancel-observation.json", {
                "trace_before_notification": events,
                "field_before_notification": before_cancel["field"],
                "held_keys_before_notification": before_cancel["held_keys"],
            })
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "constructed request cancellation"}})
        # The server may omit the cancelled request's response, as MCP allows.
        # A later ping orders the read without waiting for one.
        client.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        response = client.receive_either(2, 3)
        if response.get("id") == 3:
            response = {"result": {"cancelled_without_response": True, "structuredContent": {"ok": False}}}
            if env["PASTE_FIXTURE_SCENARIO"] in ("cancel-prepared", "cancel-dispatched"):
                # The operation's cleanup continues after the omitted reply;
                # observe its settled state rather than a mid-cleanup snapshot.
                try:
                    wait_until("cancelled operation cleanup", lambda: (
                        (lambda state: state["clipboard"] == INITIAL_CLIPBOARD and not state["held_keys"])(
                            json.loads(state_path.read_text()))))
                except TimeoutError:
                    pass
        else:
            client.receive(3)
        if env["PASTE_FIXTURE_SCENARIO"] == "gnome-start-hangs":
            # The first Start never gets its response; the next call must
            # still get the input queue.
            queued = client.rpc(4, "tools/call", {"name": "type_text", "arguments": {"text": TEST_TEXT}})
            assert queued["structuredContent"]["ok"], queued
        elif env["PASTE_FIXTURE_SCENARIO"] in CANCEL_REFOCUS_CALLS:
            # This call names no window, so any later activation is the
            # cancelled call's. Outwait the list and what may follow it.
            queued = client.rpc(4, "tools/call", {"name": "press_key", "arguments": {"key": "Escape"}})
            assert queued["structuredContent"]["ok"], queued
            wait_until("held window list reply", lambda: any(event["event"] == "ListWindowsReply" for event in json.loads(state_path.read_text())["trace"]))
            time.sleep(1)
        elif env["PASTE_FIXTURE_SCENARIO"] == "gnome-cancel-start":
            # A prompt cancellation response must not conceal a detached
            # input operation that resumes after the delayed portal reply.
            wait_until("delayed portal Start response", lambda: any(event["event"] == "StartResponse" for event in json.loads(state_path.read_text())["trace"]))
            time.sleep(.25)
        elif env["PASTE_FIXTURE_SCENARIO"] == "gnome-cancel-focus-after-grant":
            # Observe after the held focus check completes, so a prompt reply
            # cannot conceal keysyms sent once focus is verified.
            wait_until("delayed post-grant activation reply", lambda: any(event["event"] == "ActivateWindowReply" for event in json.loads(state_path.read_text())["trace"]))
            time.sleep(1.5)
        elif env["PASTE_FIXTURE_SCENARIO"] == "gnome-cancel-raw-probe":
            # Observe after support resolution as well as after the MCP reply,
            # so caller cancellation cannot conceal a detached typing command.
            trace_path = root / "raw-cli.jsonl"
            wait_until("final raw capability probe", lambda: any(event["probe"] and event["argv"] == ["type", "--file", "-"] for event in (json.loads(line) for line in trace_path.read_text().splitlines())))
            time.sleep(.25)
        if "error" in response:
            return {"rpc_error": response["error"]}
        return response.get("result", {})
    if env["PASTE_FIXTURE_SCENARIO"] == "gnome-late-chord":
        # The grant leaves 2 of the call's 60 seconds, and Control's reply
        # takes longer, so the deadline passes before the main key.
        client.timeout = 75
        return client.rpc(2, "tools/call", {"name": "press_key", "arguments": {"key": "ctrl+a"}})
    if env["PASTE_FIXTURE_SCENARIO"] in FAILED_RELEASE_CALLS:
        if env["PASTE_FIXTURE_SCENARIO"] in DRAG_SCENARIOS:
            state = client.rpc(3, "tools/call", {"name": "get_app_state", "arguments": {"include_screenshot": True}})
            assert not state["structuredContent"].get("screenshot_error"), state
        name, arguments = FAILED_RELEASE_CALLS[env["PASTE_FIXTURE_SCENARIO"]]
        return client.rpc(2, "tools/call", {"name": name, "arguments": arguments})
    arguments: dict[str, Any] = {"text": TEST_TEXT}
    if env["PASTE_FIXTURE_SCENARIO"] in WINDOW_SCENARIOS:
        arguments["window_id"] = TARGET_WINDOW
    if env["PASTE_FIXTURE_SCENARIO"] in TWO_PASTES:
        first = client.rpc(3, "tools/call", {"name": "type_text", "arguments": arguments})
        assert first["structuredContent"]["ok"], first
    return client.rpc(2, "tools/call", {"name": "type_text", "arguments": arguments})


def terminate_children() -> None:
    for proc in reversed(children):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and any(proc.poll() is None for proc in children):
        time.sleep(0.025)
    for proc in reversed(children):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for proc in reversed(children):
        try:
            proc.wait(timeout=1)
        except (subprocess.TimeoutExpired, ChildProcessError):
            pass
    reap_deadline = time.monotonic() + 2.0
    while time.monotonic() < reap_deadline:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except (ChildProcessError, OSError) as exc:
            if isinstance(exc, ChildProcessError) or exc.errno == errno.ECHILD:
                break
            raise
        if pid == 0:
            time.sleep(0.025)
    for handle in log_handles:
        try:
            handle.close()
        except OSError:
            pass


def run(binary: Path, evidence_path: Path | None) -> int:
    become_subreaper()
    root = Path(tempfile.mkdtemp(prefix="paste-backend-test-", dir="/tmp"))
    os.chmod(root, 0o700)
    for name in ("home", "config", "cache", "data", "state", "runtime", "tmp", "bin", "logs"):
        path = root / name
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
    os.chmod(root / "runtime", 0o700)
    install_ydotool_deny_shim(root)
    bus_conf = private_bus_config(root)
    state_path = root / "fixture-state.json"
    ready_path = root / "backend.ready"
    bus_address = f"unix:path={root / 'runtime' / 'bus'}"
    clean = child_env(root, bus_address=bus_address)
    report: dict[str, Any] = {
        "evidence_kind": "constructed_fake_portal_klipper_layout",
        "claim_scope": "synthetic backend behavior only; not a real KWin result",
        "expected": {
            "field": "LEFT_LITERAL_λ!_RIGHT",
            "clipboard": INITIAL_CLIPBOARD,
            "held_keys": [],
        },
    }
    scenario = clean["PASTE_FIXTURE_SCENARIO"]
    report["scenario"] = scenario
    if scenario == "targeted-no-screenshot":
        report["expected"].update({"focused_window": TARGET_WINDOW, "other_field": OTHER_FIELD})
    raw_receiver = None
    if scenario == "wtype-after-portal-denial":
        install_recording_wtype_shim(root)
        report["claim_scope"] = "constructed window-control DBus and wtype routing after portal denial; no compositor qualification"
        report["expected"].update({"focused_window": TARGET_WINDOW, "other_field": OTHER_FIELD})
    if scenario in GNOME_SCENARIOS:
        report["claim_scope"] = "synthetic GNOME-style portal routing and field behavior; no compositor qualification"
        install_supported_raw_shim(root)
        raw_receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        raw_receiver.bind(clean["YDOTOOL_SOCKET"])
        raw_receiver.setblocking(False)
    if scenario in GRANT_FOCUS_SCENARIOS:
        report["claim_scope"] = "constructed GNOME-style portal grant with a dialog focus change and window-control DBus; no compositor qualification"
        report["expected"].update({"focused_window": TARGET_WINDOW, "other_field": OTHER_FIELD})
    if scenario in CANCEL_REFOCUS_CALLS:
        report["expected"].update({"focused_window": OTHER_WINDOW, "field": INITIAL_FIELD})
    if scenario in ("gnome-forced-raw", "gnome-late-chord", "gnome-cancel-start", "gnome-no-literal-backend", "gnome-cancel-raw-probe", "gnome-cancel-focus-after-grant"):
        report["expected"]["field"] = INITIAL_FIELD
    if scenario in FAILED_RELEASE_CALLS:
        held = {"paste": ["keysym:118", "keysym:65507"], "chord": ["keysym:65507"], "drag": ["button:272"]}[scenario.rsplit("-", 1)[1]]
        report["expected"]["held_keys"] = held
        if not scenario.endswith("paste"):
            report["expected"]["field"] = INITIAL_FIELD
    if scenario in ("cancel-prepared", "write-error", "ended-paste", "frozen-paste", "slow-klipper-paste", "backend-frozen"):
        report["expected"]["field"] = INITIAL_FIELD
    if scenario in TWO_PASTES:
        report["expected"]["field"] = f"LEFT_{TEST_TEXT * 2}_RIGHT"
    if scenario in ("clipboard-changed", "targeted-copy-before-paste"):
        report["expected"]["clipboard"] = USER_CLIPBOARD
    if scenario == "targeted-copy-before-paste":
        report["expected"]["field"] = INITIAL_FIELD
    if scenario == "targeted-slow-clipboard-check":
        report["expected"].update({"field": INITIAL_FIELD, "focused_window": OTHER_WINDOW, "other_field": OTHER_FIELD})
    status = 1
    try:
        if scenario == "gnome-no-literal-backend":
            # Check the private child's PATH plus directories the server may
            # append. mask_system_wtype hid any wtype that the host has.
            wtype_paths = [root / "bin" / "wtype"] + [
                Path(directory) / "wtype" for directory in SYSTEM_COMMAND_DIRECTORIES
            ]
            report["unavailable_literal_backends"] = {
                "portal": "service omitted on private bus with no activation directories",
                "wtype_files": {str(path): path.is_file() for path in wtype_paths},
                "raw_identity_channel": "none; fixture exposes only its recording datagram socket",
            }
            if any(path.is_file() for path in wtype_paths):
                raise RuntimeError("wtype is still visible in the disposable namespace")
        bus = start_child(root, "dbus-daemon", ["/usr/bin/dbus-daemon", "--nofork", f"--config-file={bus_conf}"], clean)
        wait_until("private D-Bus socket", lambda: (root / "runtime" / "bus").is_socket())

        backend_env = child_env(root, bus_address=bus_address, backend_path=str(state_path))
        backend = start_child(
            root,
            "fake-backend",
            [sys.executable, str(Path(__file__).resolve()), "--backend", str(state_path), str(ready_path)],
            backend_env,
        )
        wait_until("fake backend D-Bus services", ready_path.exists)

        mcp_env = child_env(root, bus_address=bus_address)
        # Keep xdotool off the MCP child's initial PATH. The production
        # environment hydrator may append common command directories, but its
        # Wayland selection still rejects the XTEST route. The fake DISPLAY is
        # explicitly non-existent so it cannot inherit the host endpoint.
        mcp_env["PATH"] = str(root / "bin")
        report["mcp_environment"] = {
            "dbus_session_bus": "private fixture bus",
            "display": mcp_env["DISPLAY"],
            "wayland_display": mcp_env["WAYLAND_DISPLAY"],
            "at_spi_bus_address": "unset",
            "ydotool_socket": "task-private raw datagram socket" if raw_receiver else "private nonexistent socket",
            "desktop": mcp_env["XDG_CURRENT_DESKTOP"],
            "forced_raw": mcp_env.get("COMPUTER_USE_LINUX_FORCE_YDOTOOL_KEYBOARD") == "1",
        }
        result = call_mcp(binary, mcp_env, root)
        cancellation_observation = root / "cancel-observation.json"
        if cancellation_observation.exists():
            report["cancellation_trigger"] = json.loads(cancellation_observation.read_text())
        if result.get("isError"):
            report["mcp_result"] = result
            raise AssertionError("type_text MCP result marked isError")
        report["mcp_result"] = result

        observed = inspect_fixture_from_runner(root, bus_address)
        if raw_receiver is not None:
            datagrams = []
            while True:
                try:
                    datagrams.append(json.loads(raw_receiver.recv(65536)))
                except BlockingIOError:
                    break
            trace_path = root / "raw-cli.jsonl"
            observed["raw_cli"] = [json.loads(line) for line in trace_path.read_text().splitlines()] if trace_path.exists() else []
            observed["raw_datagrams"] = datagrams
        report["observed"] = observed
        status = 0
        failures = []
        for name, expected in report["expected"].items():
            actual = observed.get(name)
            if actual != expected:
                failures.append({"field": name, "expected": expected, "observed": actual})
        if scenario in ("paste", *TWO_PASTES) and result.get("structuredContent", {}).get("ok") is not True:
            failures.append({"field": "MCP paste ok", "expected": True, "observed": result})
        if scenario == "targeted-no-screenshot":
            inputs = [event for event in observed["trace"] if event["event"] in ("key", "semantic_paste")]
            if not inputs or any(event["window_id"] != TARGET_WINDOW for event in inputs):
                failures.append({"field": "input recipient", "expected": TARGET_WINDOW, "observed": inputs})
            requests = [event for event in observed["trace"] if event["event"] == "Screenshot"]
            if requests:
                failures.append({"field": "incidental screenshot requests", "expected": [], "observed": requests})
            if result.get("structuredContent", {}).get("ok") is not True:
                failures.append({"field": "MCP targeted typing ok", "expected": True, "observed": result})
        if scenario in ("targeted-copy-before-paste", "targeted-slow-clipboard-check"):
            action = result.get("structuredContent", {})
            if any(event["event"] == "key" for event in observed["trace"]):
                failures.append({"field": "keyboard dispatch", "expected": "none after a failed clipboard check", "observed": observed["trace"]})
            if action.get("ok") is not False or "No input was sent" not in str(action.get("message")):
                failures.append({"field": "MCP refusal", "expected": "No input was sent", "observed": result})
        if scenario in ("cancel-prepared", "write-error", "portal-error", "release-delayed", *PORTAL_FAULTS, "slow-klipper-paste", "backend-frozen", "backend-freezes"):
            if scenario in ("cancel-prepared", "write-error") and any(event["event"] == "key" for event in observed["trace"]):
                failures.append({"field": "keyboard dispatch", "expected": "none after cancellation", "observed": "key events"})
            if result.get("structuredContent", {}).get("ok"):
                failures.append({"field": "MCP ok", "expected": False, "observed": True})
        if scenario in ("portal-error", "release-delayed", "cancel-dispatched", "slow-paste", "backend-freezes"):
            paste_events = [event for event in observed["trace"] if event["event"] == "semantic_paste"]
            if len(paste_events) != 1:
                failures.append({"field": "paste submissions", "expected": 1, "observed": len(paste_events)})
        if scenario == "release-delayed":
            restores = [event for event in observed["trace"] if event["event"] == "clipboard_set" and event["value"] == INITIAL_CLIPBOARD]
            if not restores or any(event["held_keys"] for event in restores):
                failures.append({"field": "restore ordering", "expected": "restore after keyboard cleanup", "observed": restores})
            ups = [event["code"] for event in observed["trace"] if event["event"] == "key" and event["state"] == 0]
            if ups[:1] != [65507]:
                failures.append({"field": "releases", "expected": "Control's, while V's is still unanswered", "observed": ups})
        if scenario in ("release-delayed", *PORTAL_FAULTS, "slow-klipper-paste", "backend-frozen", "backend-freezes"):
            message = str(result.get("structuredContent", {}).get("message"))
            stderr = (root / "logs" / "mcp-server.log").read_text()
            expected = 1 if scenario in ("release-delayed", "frozen-paste", "backend-freezes") else 0
            if (message.count(HELD_WARNING), stderr.count(HELD_WARNING)) != (expected, expected):
                failures.append({"field": "held-key warnings in the result and on stderr", "expected": expected, "observed": {"message": message, "stderr": stderr}})
            reason = {"slow-paste": "answered a key late", "frozen-paste": "The text was not pasted", "slow-klipper-paste": "The text was not pasted", "ended-paste": "Invalid session",
                      "backend-frozen": "No input was sent", "backend-freezes": "did not confirm that it released the keys"}.get(scenario, "")
            if reason not in message:
                failures.append({"field": "MCP message", "expected": reason, "observed": message})
        if scenario == "slow-paste":
            down, up = ([event["time"] for event in observed["trace"] if event["event"] == "key" and (event["code"], event["state"]) == (118, state)] for state in (1, 0))
            if len(down) != 1 or not up or up[0] - down[0] >= REPEAT_DELAY_SECONDS:
                failures.append({"field": "time that V was down", "expected": f"under {REPEAT_DELAY_SECONDS} seconds", "observed": {"down": down, "up": up}})
        if scenario in ("frozen-paste", "slow-klipper-paste"):
            keys = [(event["code"], event["state"]) for event in observed["trace"] if event["event"] == "key"]
            if keys != [(65507, 1), (65507, 0)]:
                failures.append({"field": "keys", "expected": "only Control, released again", "observed": keys})
        if scenario in (*BACKEND_ANSWERS, "other-backend"):
            events = [event["event"] for event in observed["trace"] if event["event"] in ("key", "backend_read")]
            expected = ["backend_read"] + ([] if scenario == "backend-frozen" else ["key"] * 4 + ["backend_read"])
            expected *= 2 if scenario == "backend-restarts" else 1
            if scenario == "other-backend":
                expected = ["key"] * 8
            if events != expected:
                failures.append({"field": "keys and backend reads", "expected": expected, "observed": events})
            names = ("CreateSession", "session_read", "backend_restart", "key_lost", "backend_exit")
            events = [event["event"] for event in observed["trace"] if event["event"] in names]
            session = ["CreateSession", "session_read"]
            expected = {
                "backend-restarts": [*session, "backend_restart", *session],
                "other-backend": [*session, "backend_exit"],
            }.get(scenario, session)
            if events != expected:
                failures.append({"field": "sessions, and one question about each", "expected": expected, "observed": events})
        if scenario == "gnome-slow-type":
            action = result.get("structuredContent", {})
            message = str(action.get("message"))
            if action.get("ok") is not False or "All of the text was sent. Inspect before retrying" not in message:
                failures.append({"field": "MCP message after a late reply", "expected": "all sent, and inspect", "observed": result})
        if scenario == "ended-paste" and [event["code"] for event in observed["trace"] if event["event"] == "key_refused"] != [65507]:
            failures.append({"field": "keys sent after sharing ended", "expected": "only the refused one", "observed": observed["trace"]})
        if scenario == "wtype-after-portal-denial":
            trace = observed["trace"]
            events = [event["event"] for event in trace]
            wtype = [event for event in trace if event["event"] == "wtype"]
            if result.get("structuredContent", {}).get("ok") is not True:
                failures.append({"field": "MCP literal fallback ok", "expected": True, "observed": result})
            if len(wtype) != 1 or wtype[0]["destination_window"] != TARGET_WINDOW or wtype[0]["text"] != TEST_TEXT:
                failures.append({"field": "wtype destination", "expected": {"count": 1, "window_id": TARGET_WINDOW, "text": TEST_TEXT}, "observed": wtype})
            try:
                start = events.index("Start")
                changed = events.index("portal_focus_change", start)
                denied = events.index("StartDenied", changed)
                assert any(event["event"] == "ActivateWindow" and event["window_id"] == TARGET_WINDOW for event in trace[:start])
                assert any(event["event"] == "ListWindows" and event["focused_window"] == TARGET_WINDOW for event in trace[:start])
                assert any(event["event"] == "ActivateWindow" and event["window_id"] == TARGET_WINDOW for event in trace[denied + 1:events.index("wtype")])
                assert any(event["event"] == "ListWindows" and event["focused_window"] == TARGET_WINDOW for event in trace[denied + 1:events.index("wtype")])
            except (ValueError, AssertionError):
                failures.append({"field": "target verification after denied portal", "expected": "target activated and freshly queried before and after portal focus change", "observed": trace})
            if any(event["event"] in ("key", "literal_keysym", "semantic_paste", "clipboard_set") for event in trace):
                failures.append({"field": "denied portal dispatch", "expected": "only one wtype submission", "observed": trace})
        if scenario in CANCEL_REFOCUS_CALLS:
            events = [event["event"] for event in observed["trace"]]
            held = events.index("ListWindowsHeld")
            replied = events.index("ListWindowsReply")
            if "ActivateWindow" in events[held:]:
                failures.append({"field": "window activation after cancellation", "expected": "none", "observed": observed["trace"][held:]})
            if "key" in events[:held] or "key" not in events[held:replied]:
                failures.append({"field": "next call's key", "expected": "sent before the held window list is answered", "observed": observed["trace"]})
            if len([event for event in observed["trace"] if event["event"] == "key" and event["state"] == 1]) != 1:
                failures.append({"field": "key presses", "expected": "only the next call's", "observed": observed["trace"]})
        if scenario in FAILED_RELEASE_CALLS:
            message = str(result.get("structuredContent", {}).get("message"))
            stderr = (root / "logs" / "mcp-server.log").read_text()
            if result.get("structuredContent", {}).get("ok") is not False:
                failures.append({"field": "MCP ok after a failed release", "expected": False, "observed": result})
            if (message.count(HELD_WARNING), stderr.count(HELD_WARNING)) != (1, 1):
                failures.append({"field": "held-key warnings in the result and on stderr", "expected": 1, "observed": {"message": message, "stderr": stderr}})
            closes = [event["event"] for event in observed["trace"] if event["event"].startswith("session_close")]
            if closes != ["session_close_refused" if "held-" in scenario else "session_close"] or not any(event["event"] == "release_refused" for event in observed["trace"]):
                failures.append({"field": "release and close attempts", "expected": "refused releases, then one close", "observed": observed["trace"]})
        if scenario in GNOME_SCENARIOS:
            if scenario in ("gnome-portal-with-raw", "gnome-forced-raw") and not result.get("structuredContent", {}).get("ok"):
                failures.append({"field": "MCP ok", "expected": True, "observed": result})
            raw_dispatch = [event for event in observed["raw_cli"] if not event["probe"]]
            if scenario == "gnome-portal-with-raw":
                literal = "".join(event["text"] for event in observed["trace"] if event["event"] == "literal_keysym")
                if literal != TEST_TEXT or raw_dispatch or observed["raw_datagrams"]:
                    failures.append({"field": "literal portal routing", "expected": "literal keysyms with no raw dispatch",
                                     "observed": {"literal": literal, "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
                if any(event["event"].startswith("clipboard_") or event["event"] == "semantic_paste" for event in observed["trace"]):
                    failures.append({"field": "literal portal path", "expected": "no clipboard operations", "observed": observed["trace"]})
            elif scenario == "gnome-forced-raw":
                if len(raw_dispatch) != 1 or len(observed["raw_datagrams"]) != 1 or raw_dispatch[0].get("text") != TEST_TEXT:
                    failures.append({"field": "forced raw compatibility", "expected": "one recorded raw type dispatch",
                                     "observed": {"raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
                if any(event["event"] in ("CreateSession", "key", "literal_keysym") for event in observed["trace"]):
                    failures.append({"field": "forced raw compatibility", "expected": "no portal input", "observed": observed["trace"]})
            elif scenario == "gnome-cancel-start":
                if result.get("structuredContent", {}).get("ok"):
                    failures.append({"field": "MCP ok after cancellation", "expected": False, "observed": True})
                if raw_dispatch or observed["raw_datagrams"] or any(event["event"] in ("key", "literal_keysym") for event in observed["trace"]):
                    failures.append({"field": "cancelled Start dispatch", "expected": "no keyboard or raw input",
                                     "observed": {"portal_trace": observed["trace"], "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
            elif scenario == "gnome-late-chord":
                pressed = [event["code"] for event in observed["trace"] if event["event"] == "key" and event["state"] == 1]
                if result.get("structuredContent", {}).get("ok") is not False or pressed != [65507] or str(result).count("input may be partial") != 2:
                    failures.append({"field": "keys pressed by a chord that passed its deadline", "expected": "Control only, and a failed call",
                                     "observed": {"pressed": pressed, "result": result}})
            elif scenario == "gnome-start-hangs":
                if raw_dispatch or observed["raw_datagrams"] or "".join(event["text"] for event in observed["trace"] if event["event"] == "literal_keysym") != TEST_TEXT:
                    failures.append({"field": "cancelled Start dispatch", "expected": "only the next call's text",
                                     "observed": {"portal_trace": observed["trace"], "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
            elif scenario == "gnome-cancel-raw-probe":
                if result.get("structuredContent", {}).get("ok") is not False:
                    failures.append({"field": "MCP ok after raw-probe cancellation", "expected": False, "observed": result})
                if raw_dispatch or observed["raw_datagrams"] or any(event["event"] in ("key", "literal_keysym", "semantic_paste", "clipboard_set") for event in observed["trace"]):
                    failures.append({"field": "cancelled raw probe dispatch", "expected": "no input or clipboard mutation",
                                     "observed": {"portal_trace": observed["trace"], "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
            elif scenario == "gnome-portal-focus-after-grant":
                trace = observed["trace"]
                events = [event["event"] for event in trace]
                if result.get("structuredContent", {}).get("ok") is not True:
                    failures.append({"field": "MCP ok after granted portal", "expected": True, "observed": result})
                literal_events = [event for event in trace if event["event"] == "literal_keysym"]
                literal = "".join(event["text"] for event in literal_events)
                if literal != TEST_TEXT or any(event["window_id"] != TARGET_WINDOW for event in literal_events):
                    failures.append({"field": "literal keysym destination", "expected": {"text": TEST_TEXT, "window_id": TARGET_WINDOW}, "observed": literal_events})
                try:
                    start = events.index("Start")
                    changed = events.index("portal_focus_change", start)
                    granted = events.index("StartResponse", changed)
                    first_literal = events.index("literal_keysym", granted)
                    between = trace[granted + 1:first_literal]
                    assert any(event["event"] == "ActivateWindow" and event["window_id"] == TARGET_WINDOW for event in between)
                    assert any(event["event"] == "ListWindows" and event["focused_window"] == TARGET_WINDOW for event in between)
                except (ValueError, AssertionError):
                    failures.append({"field": "target verification after granted portal", "expected": "target activated and freshly queried between StartResponse and the first literal keysym", "observed": trace})
                if raw_dispatch or observed["raw_datagrams"] or any(event["event"].startswith("clipboard_") or event["event"] == "semantic_paste" for event in trace):
                    failures.append({"field": "granted portal path", "expected": "literal keysyms only", "observed": {"portal_trace": trace, "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
            elif scenario == "gnome-cancel-focus-after-grant":
                if result.get("structuredContent", {}).get("ok") is not False:
                    failures.append({"field": "MCP ok after cancellation during post-grant focus check", "expected": False, "observed": result})
                if raw_dispatch or observed["raw_datagrams"] or any(event["event"] in ("key", "literal_keysym", "semantic_paste", "clipboard_set") for event in observed["trace"]):
                    failures.append({"field": "cancelled post-grant dispatch", "expected": "no keyboard, raw, or clipboard input",
                                     "observed": {"portal_trace": observed["trace"], "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
            elif scenario == "gnome-no-literal-backend":
                if observed["portal_owner_present"]:
                    failures.append({"field": "portal availability", "expected": False, "observed": True})
                if result.get("structuredContent", {}).get("ok") is not False:
                    failures.append({"field": "MCP ok without literal backend", "expected": False, "observed": result})
                if raw_dispatch or observed["raw_datagrams"] or any(event["event"] in ("key", "literal_keysym", "semantic_paste", "clipboard_set") for event in observed["trace"]):
                    failures.append({"field": "unverified automatic fallback", "expected": "no input or clipboard mutation",
                                     "observed": {"portal_trace": observed["trace"], "raw_dispatch": raw_dispatch, "datagrams": observed["raw_datagrams"]}})
        report["assertions"] = {"pass": not failures, "failures": failures}
        if failures:
            status = 1
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        status = 1
    finally:
        if "observed" not in report and ready_path.exists():
            try:
                report["observed"] = inspect_fixture_from_runner(root, bus_address)
            except Exception as exc:
                report["fixture_read_error"] = f"{type(exc).__name__}: {exc}"
        terminate_children()
        if raw_receiver is not None:
            raw_receiver.close()
        report["exit_status"] = status
        if evidence_path is not None:
            evidence_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            evidence_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
        shutil.rmtree(root, ignore_errors=True)
    return status


def mask_system_wtype() -> None:
    """Run this scenario again where every wtype of the host is /dev/null."""
    visible = {
        str((Path(directory) / "wtype").resolve())
        for directory in SYSTEM_COMMAND_DIRECTORIES
        if (Path(directory) / "wtype").is_file()
    }
    if visible:
        masks = [part for path in sorted(visible) for part in ("--ro-bind", "/dev/null", path)]
        os.execv("/usr/bin/bwrap", [
            "bwrap", "--dev-bind", "/", "/", *masks, "--die-with-parent", "--",
            sys.executable, *(["-I"] if sys.flags.isolated else []), *sys.argv,
        ])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, help="path to computer-use-linux MCP binary")
    parser.add_argument("--save-evidence", type=Path, help="optional path for synthetic-only JSON result")
    parser.add_argument("--scenario", choices=("paste", "cancel-prepared", "cancel-dispatched", "clipboard-changed", "write-error", "portal-error", "release-delayed", *PORTAL_FAULTS, "slow-klipper-paste", "backend-frozen", "backend-freezes", "backend-restarts", "other-backend", "gnome-slow-type", "gnome-portal-with-raw", "gnome-forced-raw", "gnome-cancel-start", "gnome-start-hangs", "gnome-no-literal-backend", "gnome-cancel-raw-probe", "wtype-after-portal-denial", "targeted-no-screenshot", "targeted-copy-before-paste", "targeted-slow-clipboard-check", "gnome-portal-focus-after-grant", "gnome-cancel-focus-after-grant", "gnome-late-chord", *CANCEL_REFOCUS_CALLS, *FAILED_RELEASE_CALLS), default="paste")
    parser.add_argument("--backend", nargs=2, metavar=("STATE", "READY"), help=argparse.SUPPRESS)
    parser.add_argument("--inspect", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.backend:
        return backend_main(Path(args.backend[0]), Path(args.backend[1]))
    if args.inspect:
        snapshot = inspect_backend(os.environ)
        print(json.dumps(snapshot, ensure_ascii=False))
        return 0
    if args.binary is None:
        parser.error("--binary is required")
    if args.scenario == "gnome-no-literal-backend":
        mask_system_wtype()
    os.environ["PASTE_FIXTURE_SCENARIO"] = args.scenario
    binary = args.binary.expanduser().resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("--binary must be an executable file")
    return run(binary, args.save_evidence)


if __name__ == "__main__":
    raise SystemExit(main())
