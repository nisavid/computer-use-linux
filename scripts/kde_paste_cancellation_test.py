#!/usr/bin/env python3
"""Exercise KDE literal paste through stdio MCP and private D-Bus services."""

import contextlib
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib


PORTAL = "org.freedesktop.portal.Desktop"
DESKTOP = "/org/freedesktop/portal/desktop"
REMOTE = "org.freedesktop.portal.RemoteDesktop"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"
KLIPPER = "org.kde.klipper"
CLIPBOARD = "org.kde.klipper.klipper"
CONTROL = "org.computeruse.PrivateFixture"
CONTROL_PATH = "/org/computeruse/PrivateFixture"

ORIGINAL = "PREVIOUS_CLIPBOARD"
PREPARED = "LITERAL_λ!"
INITIAL_FIELD = "LEFT_OLD_RIGHT"
PASTED_FIELD = "LEFT_" + PREPARED + "_RIGHT"
EXTERNAL = "EXTERNAL_COPY"
XK_CONTROL_L = 0xFFE3
XK_V = 0x76
# Programmer Dvorak symbols at the evdev positions the server may send. The
# QWERTY V position produces k, so a physical Ctrl+V chord does not paste.
DVORAK_CODES = {1: 0xFF1B, 29: XK_CONTROL_L, 42: 0xFFE1, 47: 0x6B, 110: 0xFF63}
PASTE_KEYS = [["sym", XK_CONTROL_L, 1], ["sym", XK_V, 1], ["sym", XK_V, 0], ["sym", XK_CONTROL_L, 0]]
ESCAPE_KEYS = [["code", 1, 1], ["code", 1, 0]]
# A portal that does not answer V's press in time gets V's release twice, because
# the first one may have overtaken the press.
SLOW_PASTE_KEYS = PASTE_KEYS[:3] + PASTE_KEYS[2:]
RAW_COMMANDS = {"xdotool", "ydotool", "wtype"}
SHIMS = RAW_COMMANDS | {"systemctl", "gdbus", "busctl", "ibus"}
START_CASES = {"cancel-start-success", "cancel-start-denied"}
CANCELLATION_CASES = START_CASES | {"cancel-read", "cancel-prepared", "cancel-dispatched"}
PASTE_REPLY_TIMEOUT = "paste-reply-timeout"
CLIPBOARD_CHANGED = "clipboard-changed"
# Fake Klipper ignores an empty write, leaving the previous clipboard in place.
EMPTY_TEXT = "empty-text"
# After an ambiguous write, cleanup's read and restoring write are each slow;
# together they exceed one cleanup bound, but each fits its own.
SLOW_CLEANUP_READ = "slow-cleanup-read"
# Fake portal never answers the typing request's Start. A cancelled call must
# still free the input queue, and a closed stdin must end the server.
START_HANGS = "start-hangs"
START_HANGS_EOF = "start-hangs-eof"
# These end the server, or its cleanup, during or right after the paste chord.
# After closed stdin, rmcp drains its responses for up to five seconds. The late
# case makes cleanup outlast that and sends SIGTERM in between.
EXIT_EOF_LATE_SIGTERM = "exit-eof-late-sigterm"
# In this case the portal never answers the V press. The server gives up on it
# after 3 seconds, but about 1 second after a signal, and then releases Control. That
# release within this time of the press therefore shows that it handled the signal.
SECOND_SIGNAL = "exit-second-signal"
ACKNOWLEDGED_SECONDS = 2.5
EXIT_CASES = {
    "exit-eof", "exit-sigterm", "exit-eof-sigterm", EXIT_EOF_LATE_SIGTERM,
    SECOND_SIGNAL, "exit-restore-fails",
}
LATE_SIGTERM_SECONDS = 5.3
# These cases then send SIGTERM while Klipper holds a reply of the cleanup, so
# that the server cannot finish first. It waits at most KLIPPER_SECONDS for that
# reply.
CLEANUP_BARRIERS = {
    "exit-eof-sigterm": "clipboard_read_reply",
    EXIT_EOF_LATE_SIGTERM: "clipboard_write_reply",
    SECOND_SIGNAL: "clipboard_read_reply",
}
KLIPPER_SECONDS = 3
# With this suffix, the server's stderr is a pipe that nobody reads any more.
CLOSED_STDERR = "-closed-stderr"
CLOSED_STDERR_CASES = {f"exit-restore-fails{CLOSED_STDERR}", f"{SECOND_SIGNAL}{CLOSED_STDERR}"}
# Fake portal never answers the press of a press_key call, and stdin closes.
KEY_REPLY_WITHHELD = "key-reply-withheld"
# Cleanup's clipboard read and write, in milliseconds.
SLOW_CLIPBOARD_MS = {SLOW_CLEANUP_READ: (2200, 1500), EXIT_EOF_LATE_SIGTERM: (1900, None)}
# The call spends most of its 60 seconds waiting for Start. A paste with too
# little time left is refused: the latest start for a short text is 55.5 seconds.
# One that just fits is finished: over a slow portal, it gets its first key's
# reply after the latest start, and the deadline passes in the middle of its keys.
# The times count from the call.
LATE_REFUSED = "late-refused"
LATE_SENT = "late-sent"
LATE_START_MS = {LATE_REFUSED: 56_500, LATE_SENT: 54_700}
LATEST_START_SECONDS = 55.5
SLOW_KEY_MS = 2700
# A key that is down for less than this does not repeat on KDE by default.
REPEAT_DELAY_SECONDS = 0.6
CALL_SECONDS = 60
# The shortest time between the last key release and the clipboard restore.
SETTLE_SECONDS = 1.5
NOT_RESTORED = "The previous KDE clipboard contents were not restored."
# Each refusal case must end without keyboard input or raw-helper launches.
REFUSAL_CASES = {"read-error", "write-error", "start-denied", SLOW_CLEANUP_READ, LATE_REFUSED}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def append_json(path, value):
    with path.open("a", encoding="utf-8") as stream:
        print(json.dumps(value, ensure_ascii=False), file=stream)


def wait_for(predicate, seconds, description):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result is not None:
            return result
        time.sleep(0.01)
    raise TimeoutError(description)


class State:
    def __init__(self, output, mode):
        self.output = output
        self.mode = mode
        self.pending_reply = None
        self.barrier_kind = None
        self.barrier_time = None
        self.clipboard = ORIGINAL
        self.field = INITIAL_FIELD
        self.keys = []
        self.held = set()
        self.sessions = {}
        self.requests = []
        self.starts = 0
        self.record("fixture_started")

    def record(self, event, **fields):
        append_json(self.output / "dbus.jsonl", {
            "time": time.monotonic(), "event": event, **fields,
        })
        snapshot = {
            "clipboard": self.clipboard,
            "field": self.field,
            "keys": self.keys,
            "held": sorted(self.held),
            "pending": self.pending_reply is not None,
            "barrier_kind": self.barrier_kind,
            "barrier_time": self.barrier_time,
        }
        temporary = self.output / "snapshot.tmp"
        temporary.write_text(json.dumps(snapshot), encoding="utf-8")
        temporary.replace(self.output / "snapshot.json")

    def hold_reply(self, kind, reply, **fields):
        require(self.barrier_kind is None, "fixture barrier repeated")
        self.pending_reply = reply
        self.barrier_kind = kind
        self.barrier_time = time.monotonic()
        self.record(f"{kind}_held", **fields)

    def release_barrier(self):
        reply = self.pending_reply
        require(reply is not None, "fixture reply is not pending")
        self.pending_reply = None
        self.record(f"{self.barrier_kind}_released")
        reply()
        return GLib.SOURCE_REMOVE

    def key(self, session, route, number, state):
        require(str(session) in self.sessions, "unknown portal session")
        number, state = int(number), int(state)
        identity = (route, number)
        symbol = number if route == "sym" else DVORAK_CODES.get(number)
        if state == 1:
            self.held.add(identity)
            # The synthetic field pastes on the effective Ctrl+v symbols.
            control = any(
                (held_route == "sym" and held == XK_CONTROL_L)
                or (held_route == "code" and DVORAK_CODES.get(held) == XK_CONTROL_L)
                for held_route, held in self.held
            )
            if symbol == XK_V and control:
                self.field = "LEFT_" + self.clipboard + "_RIGHT"
        else:
            self.held.discard(identity)
            if self.mode == CLIPBOARD_CHANGED and identity == ("sym", XK_V):
                # Another application copies while the paste is in progress.
                self.clipboard = EXTERNAL
                self.record("external_clipboard_change", value=EXTERNAL)
        self.keys.append([route, number, state])
        self.record("keyboard", session=str(session), route=route, number=number, state=state)


class RequestObject(dbus.service.Object):
    @dbus.service.signal(REQUEST, signature="ua{sv}")
    def Response(self, code, results):
        pass


class SessionObject(dbus.service.Object):
    @dbus.service.method(SESSION, in_signature="", out_signature="")
    def Close(self):
        pass


def portal_path(sender, kind, token):
    sender_component = sender.lstrip(":").replace(".", "_")
    return f"{DESKTOP}/{kind}/{sender_component}/{token}"


class Portal(dbus.service.Object):
    def __init__(self, name, state):
        super().__init__(name, DESKTOP)
        self.name = name
        self.state = state
        self.withheld_v_reply = None

    def respond(self, sender, options, results, *, start_code=None, hold=False):
        path = portal_path(sender, "request", options["handle_token"])
        request = RequestObject(self.name, path)
        self.state.requests.append(request)

        def send_response():
            if start_code is not None:
                self.state.record("start_response_sent", code=start_code, request=path)
            request.Response(dbus.UInt32(start_code or 0), dbus.Dictionary(results, signature="sv"))
            return GLib.SOURCE_REMOVE

        if hold:
            self.state.hold_reply("start_response", send_response, code=start_code, request=path)
        else:
            GLib.idle_add(send_response)
        return dbus.ObjectPath(path)

    @dbus.service.method(REMOTE, in_signature="a{sv}", out_signature="o", sender_keyword="sender")
    def CreateSession(self, options, sender):
        session = portal_path(sender, "session", options["session_handle_token"])
        self.state.sessions[session] = SessionObject(self.name, session)
        self.state.record("create_session", sender=sender, session=session)
        return self.respond(sender, options, {"session_handle": dbus.String(session, variant_level=1)})

    @dbus.service.method(REMOTE, in_signature="oa{sv}", out_signature="o", sender_keyword="sender")
    def SelectDevices(self, session, options, sender):
        require(str(session) in self.state.sessions, "unknown portal session")
        require(int(options["types"]) == 1, "expected keyboard-only device selection")
        return self.respond(sender, options, {})

    @dbus.service.method(REMOTE, in_signature="osa{sv}", out_signature="o", sender_keyword="sender")
    def Start(self, session, parent_window, options, sender):
        require(str(session) in self.state.sessions, "unknown portal session")
        self.state.record("start_session", session=str(session))
        self.state.starts += 1
        hold = self.state.mode in START_CASES and self.state.barrier_kind is None
        # start-denied refuses only the typing request's consent.
        denied = (self.state.mode == "start-denied" and self.state.starts == 1) or (
            hold and self.state.mode == "cancel-start-denied"
        )
        code = 2 if denied else 0
        results = {} if code else {"devices": dbus.UInt32(1, variant_level=1)}
        if self.state.mode in LATE_START_MS and self.state.starts == 1:
            hold = True
            elapsed = time.monotonic() - call_time(self.state.output)
            GLib.timeout_add(LATE_START_MS[self.state.mode] - int(elapsed * 1000), self.state.release_barrier)
        elif self.state.mode in (START_HANGS, START_HANGS_EOF) and self.state.starts == 1:
            hold = True
        return self.respond(sender, options, results, start_code=code, hold=hold)

    @dbus.service.method(
        REMOTE, in_signature="oa{sv}iu", out_signature="", async_callbacks=("reply", "error"),
    )
    def NotifyKeyboardKeycode(self, session, options, number, state, reply, error):
        self.notify_key(session, "code", number, state, reply)

    @dbus.service.method(
        REMOTE, in_signature="oa{sv}iu", out_signature="", async_callbacks=("reply", "error"),
    )
    def NotifyKeyboardKeysym(self, session, options, number, state, reply, error):
        self.notify_key(session, "sym", number, state, reply)

    def notify_key(self, session, route, number, state, reply):
        self.state.key(session, route, number, state)
        pressed = [route, int(number), int(state)]
        if self.state.mode in (PASTE_REPLY_TIMEOUT, SECOND_SIGNAL) and pressed == PASTE_KEYS[1]:
            # The key has already changed the synthetic field. Keep the
            # reply pending while continuing to serve release notifications.
            self.withheld_v_reply = reply
            self.state.record("paste_reply_withheld", session=str(session))
            return
        if self.state.mode == KEY_REPLY_WITHHELD and pressed == ESCAPE_KEYS[0]:
            self.withheld_key_reply = reply
            return
        if (
            self.state.mode == "cancel-dispatched"
            and pressed == PASTE_KEYS[0]
            and self.state.barrier_kind is None
        ):
            self.state.hold_reply("first_ctrl_reply", reply, session=str(session))
            return
        if self.state.mode == LATE_SENT and route == "sym":
            GLib.timeout_add(SLOW_KEY_MS, lambda: reply() and False)
            return
        reply()


class Klipper(dbus.service.Object):
    def __init__(self, name, state):
        super().__init__(name, "/klipper")
        self.state = state

    @dbus.service.method(
        CLIPBOARD, in_signature="", out_signature="s", async_callbacks=("reply", "error"),
    )
    def getClipboardContents(self, reply, error):
        self.state.record("clipboard_read", value=self.state.clipboard)
        value = self.state.clipboard
        # The server also reads right before Control and right before V.
        cleaning = PASTE_KEYS[2] in self.state.keys
        if self.state.mode == "read-error" or (
            self.state.mode == "exit-restore-fails" and cleaning
        ):
            error(dbus.exceptions.DBusException(
                "fixture read failure", name="org.computeruse.Fixture.ReadFailed",
            ))
            return
        cleanup_read = (
            CLEANUP_BARRIERS.get(self.state.mode) == "clipboard_read_reply" and cleaning
        )
        if self.state.mode == "cancel-read" and self.state.barrier_kind is None or cleanup_read:
            self.state.hold_reply("clipboard_read_reply", lambda: reply(value), value=value)
            return
        cleaning = cleaning or self.state.mode == SLOW_CLEANUP_READ
        if self.state.mode in SLOW_CLIPBOARD_MS and value == PREPARED and cleaning:
            def slow_read():
                self.state.record("slow_clipboard_read_reply", value=value)
                reply(value)
                return GLib.SOURCE_REMOVE

            GLib.timeout_add(SLOW_CLIPBOARD_MS[self.state.mode][0], slow_read)
            return
        reply(value)

    @dbus.service.method(
        CLIPBOARD, in_signature="s", out_signature="", async_callbacks=("reply", "error"),
    )
    def setClipboardContents(self, value, reply, error):
        if self.state.mode == EMPTY_TEXT and not value:
            self.state.record("clipboard_write", value="", ignored=True)
            reply()
            return
        if self.state.mode in SLOW_CLIPBOARD_MS and value == ORIGINAL:
            def slow_write():
                self.state.clipboard = str(value)
                self.state.record("clipboard_write", value=str(value), slow=True)
                reply()
                return GLib.SOURCE_REMOVE

            if self.state.mode in CLEANUP_BARRIERS:
                self.state.hold_reply("clipboard_write_reply", slow_write, value=str(value))
            else:
                GLib.timeout_add(SLOW_CLIPBOARD_MS[self.state.mode][1], slow_write)
            return
        self.state.clipboard = str(value)
        if self.state.mode == "cancel-prepared" and value == PREPARED:
            self.state.hold_reply("prepared_reply", reply, value=str(value))
            return
        self.state.record("clipboard_write", value=str(value))
        if self.state.mode in ("write-error", SLOW_CLEANUP_READ) and value == PREPARED:
            # The write took effect, but its caller observes a failure.
            error(dbus.exceptions.DBusException(
                "fixture ambiguous write", name="org.computeruse.Fixture.WriteFailed",
            ))
            return
        reply()


class Control(dbus.service.Object):
    def __init__(self, name, state):
        super().__init__(name, CONTROL_PATH)
        self.state = state

    @dbus.service.method(CONTROL, in_signature="", out_signature="")
    def ReleaseBarrier(self):
        self.state.release_barrier()


def serve(address, output, mode):
    DBusGMainLoop(set_as_default=True)
    bus = dbus.bus.BusConnection(address)
    state = State(output, mode)
    objects = [
        cls(dbus.service.BusName(name, bus=bus, do_not_queue=True), state)
        for cls, name in [(Portal, PORTAL), (Klipper, KLIPPER), (Control, CONTROL)]
    ]
    state.record("fixture_ready", owner=bus.get_unique_name())
    (output / "ready").touch()
    GLib.MainLoop().run()
    del objects


@contextlib.contextmanager
def child(command, environment, stderr, *, mcp=False, closed_stderr=False):
    with contextlib.ExitStack() as stack:
        if closed_stderr:
            unread, error = os.pipe()
            os.close(unread)
            stack.callback(os.close, error)
        else:
            error = stack.enter_context(stderr.open("wb"))
        process = subprocess.Popen(
            command, env=environment, stderr=error,
            stdin=subprocess.PIPE if mcp else subprocess.DEVNULL,
            stdout=subprocess.PIPE if mcp else subprocess.DEVNULL,
        )
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            if mcp:
                process.stdin.close()
                process.stdout.close()
            stderr.with_suffix(".exit").write_text(f"{process.returncode}\n")


class Client:
    def __init__(self, process, output):
        self.process = process
        self.output = output
        self.buffer = b""
        self.inbox = {}

    def send(self, **message):
        frame = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False)
        wire = frame.encode("utf-8") + b"\n"
        with (self.output / "mcp.stdin").open("ab") as stream:
            stream.write(wire)
        append_json(self.output / "client.jsonl", {
            "time": time.monotonic(), "event": "send", "message": message,
        })
        self.process.stdin.write(wire)
        self.process.stdin.flush()

    def receive(self, request_id, deadline):
        while request_id not in self.inbox:
            if b"\n" not in self.buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise TimeoutError(f"MCP response {request_id}")
                chunk = os.read(self.process.stdout.fileno(), 65536)
                require(chunk, f"MCP stdout closed while waiting for {request_id}")
                with (self.output / "mcp.stdout").open("ab") as stream:
                    stream.write(chunk)
                self.buffer += chunk
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            frame = json.loads(line)
            append_json(self.output / "client.jsonl", {
                "time": time.monotonic(), "event": "receive", "message": frame,
            })
            if "id" in frame:
                self.inbox[frame["id"]] = frame
        return self.inbox.pop(request_id)

    def tool(self, request_id, name, **arguments):
        self.send(id=request_id, method="tools/call", params={"name": name, "arguments": arguments})


def action_payload(frame):
    result = frame.get("result", {})
    if result.get("isError"):
        return None
    action = result.get("structuredContent")
    if action is None:
        for item in result.get("content", []):
            if item.get("type") == "text":
                action = json.loads(item["text"])
                break
    return action


def action_ok(frame):
    action = action_payload(frame)
    return isinstance(action, dict) and action.get("ok") is True


def snapshot(output):
    return json.loads((output / "snapshot.json").read_text(encoding="utf-8"))


def fixture_events(output):
    return [
        json.loads(line)
        for line in (output / "dbus.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def call_time(output):
    """When the client sent the typing call."""
    lines = (output / "client.jsonl").read_text(encoding="utf-8").splitlines()
    return next(event["time"] for event in map(json.loads, lines) if event["message"].get("id") == 2)


def cancel_at_barrier(client, control, output, mode):
    accepted = wait_for(
        lambda: snapshot(output)["barrier_time"], 8, f"{mode} barrier was not held",
    )
    gate_deadline = accepted + 2
    before = snapshot(output)
    require(before["pending"] and before["field"] == INITIAL_FIELD, "invalid barrier state")
    if mode == "cancel-dispatched":
        require(
            before["barrier_kind"] == "first_ctrl_reply"
            and before["clipboard"] == PREPARED
            and before["keys"] == PASTE_KEYS[:1]
            and before["held"] == [PASTE_KEYS[0][:2]],
            "expected exactly the first Ctrl press at the barrier",
        )
    else:
        expected_kind, expected_clipboard = {
            "cancel-read": ("clipboard_read_reply", ORIGINAL),
            "cancel-prepared": ("prepared_reply", PREPARED),
        }.get(mode, ("start_response", ORIGINAL))
        require(
            before["barrier_kind"] == expected_kind
            and before["clipboard"] == expected_clipboard
            and not before["keys"]
            and not before["held"],
            "expected a held barrier before any keyboard dispatch",
        )
    client.send(method="notifications/cancelled", params={"requestId": 2})
    if mode == "cancel-dispatched":
        # Queue the next public input while the first operation still owns cleanup.
        client.tool(4, "press_key", key="Escape")
    client.send(id=3, method="ping")
    pong = client.receive(3, gate_deadline)
    require("result" in pong, "cancellation ordering ping failed")
    held = snapshot(output)
    require(held["pending"] and held["keys"] == before["keys"], "barrier changed before release")
    remaining = gate_deadline - time.monotonic()
    require(remaining > 0, "fixture reply barrier expired")
    control.ReleaseBarrier(timeout=remaining)
    require(time.monotonic() < gate_deadline, "fixture reply release missed barrier budget")


def check_paste_effect(events, after_probe):
    require(
        after_probe["field"] == PASTED_FIELD and after_probe["clipboard"] == ORIGINAL,
        "fixture paste effect or clipboard restoration missing",
    )
    writes = [(index, event["value"]) for index, event in enumerate(events)
              if event["event"] == "clipboard_write"]
    require([value for _, value in writes] == [PREPARED, ORIGINAL], "paste write or restore repeated")
    require(writes[-1][0] < escape_index(events), "queued Escape dispatched before clipboard restoration")


def check_settled(events):
    """The previous text must not come back before the paste has settled."""
    released = max(event["time"] for event in events
                   if event["event"] == "keyboard" and event["route"] == "sym" and event["state"] == 0)
    restores = [event["time"] for event in events
                if event["event"] == "clipboard_write" and event["value"] == ORIGINAL]
    if len(restores) != 1 or restores[0] - released < SETTLE_SECONDS:
        print(f"RED: clipboard_restored_before_paste_settled {[at - released for at in restores]}",
              file=sys.stderr)
        return 1
    return 0


def stop_unanswered_key(client, output):
    """Close stdin while press_key waits for the portal to answer its press."""
    client.tool(2, "press_key", key="Escape")
    wait_for(
        lambda: True if snapshot(output)["keys"] == ESCAPE_KEYS else None, 8, "no released key",
    )
    client.process.stdin.close()
    message = (action_payload(client.receive(2, time.monotonic() + 5)) or {}).get("message", "")
    require(client.process.wait(timeout=8) == 0, "unexpected exit status")
    final = snapshot(output)
    released = ESCAPE_KEYS + ESCAPE_KEYS[1:]
    require(final["keys"] == released and not final["held"], "the pressed key was not released again")
    if message.count("input may be partial, inspect before retrying") != 1:
        print(f"RED: stopped_key_omitted_partial_input {message}", file=sys.stderr)
        return 1
    return 0


def signal_delivered(process, number):
    """Whether the process has taken the signal, which its handler then reports."""
    status = Path(f"/proc/{process.pid}/status").read_text(encoding="utf-8")
    pending = [int(line.split()[1], 16) for line in status.splitlines()
               if line.startswith(("SigPnd:", "ShdPnd:"))]
    return not any(mask >> (number - 1) & 1 for mask in pending)


def first_signal_handled(output):
    """Wait for Control's release, which acknowledges the first signal."""
    wait_for(lambda: True if snapshot(output)["keys"] == SLOW_PASTE_KEYS else None, 8, "keys not released")
    times = [event["time"] for event in fixture_events(output) if event["event"] == "keyboard"]
    require(times[-1] - times[1] < ACKNOWLEDGED_SECONDS,
            f"no release acknowledged the first signal in time: {times[-1] - times[1]:.2f} seconds")


def signal_during_cleanup(client, control, output, mode):
    """Send the last signal while Klipper holds the cleanup; return when."""
    mcp = client.process
    ended = time.monotonic()
    kind = CLEANUP_BARRIERS[mode]
    held_at = wait_for(lambda: snapshot(output)["barrier_time"], 8, f"{kind} was not held")
    require(snapshot(output)["barrier_kind"] == kind, "the cleanup was held elsewhere")
    if mode == EXIT_EOF_LATE_SIGTERM:
        # rmcp's five seconds have to pass. The barrier keeps the cleanup from
        # ending first.
        time.sleep(max(0, ended + LATE_SIGTERM_SECONDS - time.monotonic()))
    signalled = time.monotonic()
    mcp.send_signal(signal.SIGTERM)
    if mode != SECOND_SIGNAL:
        wait_for(lambda: True if signal_delivered(mcp, signal.SIGTERM) else None, 2, "signal pending")
        control.ReleaseBarrier(timeout=2)
    # A server that ignores the second signal exits about KLIPPER_SECONDS after the
    # hold. 0.5 seconds and the caller's limit of 2 stay below that.
    allowed = 0.5 if mode == SECOND_SIGNAL else KLIPPER_SECONDS
    require(time.monotonic() < held_at + allowed,
            "inconclusive: the test process was too slow to hold the cleanup")
    return signalled


def end_after_chord(client, control, output, mode, closed_stderr):
    """End the server once the paste's keys are sent; return 0 if its cleanup was right."""
    mcp = client.process
    sent = PASTE_KEYS[:3] if mode == SECOND_SIGNAL else PASTE_KEYS
    wait_for(lambda: True if snapshot(output)["keys"] == sent else None, 8, "no paste chord")
    require(snapshot(output)["clipboard"] == PREPARED, "the clipboard was restored too early")
    if mode.startswith("exit-eof"):
        mcp.stdin.close()
    else:
        mcp.send_signal(signal.SIGTERM)
    if mode == SECOND_SIGNAL:
        # Two pending SIGTERMs would count as one.
        first_signal_handled(output)
    if mode in CLEANUP_BARRIERS:
        signalled = signal_during_cleanup(client, control, output, mode)
    status = mcp.wait(timeout=15)
    expected = 0 if mode == "exit-eof" else -signal.SIGTERM
    require(status == expected, f"unexpected exit status {status}")
    final = snapshot(output)
    sent = SLOW_PASTE_KEYS if mode == SECOND_SIGNAL else PASTE_KEYS
    require(final["keys"] == sent and not final["held"], "expected one released chord")
    require(final["field"] == PASTED_FIELD, "the paste did not land")
    log = "" if closed_stderr else (output / "mcp.stderr").read_text(encoding="utf-8")
    require(PREPARED not in log and ORIGINAL not in log, "clipboard text reached stderr")
    # One read before the write, one before each key of the chord, and the cleanup's.
    reads = sum(event["event"] == "clipboard_read" for event in fixture_events(output))
    if mode in (SECOND_SIGNAL, "exit-restore-fails"):
        require(final["clipboard"] == PREPARED, "the clipboard was restored")
        require(closed_stderr or log.count(NOT_RESTORED) == 1, "expected one line about the clipboard")
        if mode == SECOND_SIGNAL:
            # Klipper never answers, so a cleanup that goes on takes KLIPPER_SECONDS.
            require(reads == 4 and snapshot(output)["pending"], "the cleanup was not held")
            require(time.monotonic() - signalled < 2, "the second signal did not end the cleanup")
        else:
            require(reads == 4, f"expected one restore attempt, saw {reads - 3}")
        return 0
    require(NOT_RESTORED not in log, "a restored clipboard was reported as not restored")
    return check_settled(fixture_events(output))


def escape_index(events):
    return next(
        index for index, event in enumerate(events)
        if event["event"] == "keyboard" and event["route"] == "code"
        and event["number"] == 1 and event["state"] == 1
    )


def fixture_environment(root, output):
    environment = {
        "PATH": str(root / "bin"),
        "LANG": "C.UTF-8",
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_RUNTIME_DIR": str(root / "runtime"),
        "XDG_CURRENT_DESKTOP": "KDE",
        "XDG_SESSION_DESKTOP": "KDE",
        "DESKTOP_SESSION": "KDE",
        "XDG_SESSION_TYPE": "wayland",
        "DISPLAY": ":98765",
        "WAYLAND_DISPLAY": "fixture-no-wayland",
        "XAUTHORITY": str(root / "runtime" / "no-xauthority"),
        "HYPRLAND_INSTANCE_SIGNATURE": "fixture-no-hyprland",
        "YDOTOOL_SOCKET": str(root / "runtime" / "no-ydotool"),
        "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={root}/runtime/no-system-bus",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={root}/runtime/bus",
        "COMPUTER_USE_LINUX_FORCE_PORTAL_KEYBOARD": "1",
        "CU_DISABLE_ABS_POINTER": "1",
        "FIXTURE_DENIALS": str(output / "denied.jsonl"),
    }
    for directory in ("bin", "home", "tmp", "config", "cache", "data", "state", "runtime"):
        (root / directory).mkdir(mode=0o700)
    for name in sorted(SHIMS):
        shim = root / "bin" / name
        shim.write_text(
            "#!/usr/bin/python3\n"
            "import json, os, sys\n"
            "with open(os.environ['FIXTURE_DENIALS'], 'a') as stream:\n"
            "    print(json.dumps({'command': os.path.basename(sys.argv[0]),"
            " 'arguments': sys.argv[1:]}), file=stream)\n"
            "sys.exit(125)\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
        require(shutil.which(name, path=environment["PATH"]) == str(shim), f"wrong {name} shim")
        probe = subprocess.run([str(shim), "--fixture-preflight"], env=environment, timeout=2)
        require(probe.returncode == 125, f"{name} shim failed closed preflight")
    (output / "denied.jsonl").rename(output / "deny-preflight.jsonl")
    return environment


def bus_config(root):
    path = root / "dbus.conf"
    path.write_text(f"""<busconfig>
  <type>session</type>
  <listen>unix:path={root}/runtime/bus</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow own="*"/>
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
  </policy>
</busconfig>
""", encoding="utf-8")
    return path


def scenario(binary, output, mode):
    closed_stderr = mode in CLOSED_STDERR_CASES
    mode = mode.removesuffix(CLOSED_STDERR)
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="cul-paste-", dir="/tmp") as directory:
        root = Path(directory)
        environment = fixture_environment(root, output)
        address = environment["DBUS_SESSION_BUS_ADDRESS"]
        config = bus_config(root)
        shutil.copyfile(config, output / "dbus.conf")
        daemon = ["/usr/bin/dbus-daemon", "--nofork", "--nopidfile", f"--config-file={config}"]
        service = [sys.executable, "-I", "-B", __file__, "--serve", address, str(output), mode]
        with child(daemon, environment, output / "dbus.stderr") as bus_process:
            wait_for(
                lambda: True if (root / "runtime/bus").is_socket() else None,
                3, "private bus socket unavailable",
            )
            require(bus_process.poll() is None, "private bus exited")
            with child(service, environment, output / "service.stderr") as service_process:
                wait_for(
                    lambda: True if (output / "ready").exists() else None,
                    3, "fake services did not register",
                )
                require(service_process.poll() is None, "fake services exited")
                bus = dbus.bus.BusConnection(address)
                owners = {name: str(bus.get_name_owner(name)) for name in (PORTAL, KLIPPER, CONTROL)}
                require(len(set(owners.values())) == 1, "unexpected fixture owners")
                append_json(output / "owners.jsonl", owners)
                control = dbus.Interface(
                    bus.get_object(CONTROL, CONTROL_PATH, introspect=False), CONTROL,
                )
                with child([binary, "mcp"], environment, output / "mcp.stderr", mcp=True,
                           closed_stderr=closed_stderr) as mcp:
                    client = Client(mcp, output)
                    client.send(id=1, method="initialize", params={
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "kde-paste-cancellation-fixture", "version": "1"},
                    })
                    initialized = client.receive(1, time.monotonic() + 5)
                    require(initialized.get("result", {}).get("protocolVersion"), "initialize failed")
                    client.send(method="notifications/initialized")
                    if mode == KEY_REPLY_WITHHELD:
                        return stop_unanswered_key(client, output)
                    client.tool(2, "type_text", text="" if mode == EMPTY_TEXT else PREPARED)
                    if mode in EXIT_CASES:
                        return end_after_chord(client, control, output, mode, closed_stderr)
                    if mode in (START_HANGS, START_HANGS_EOF):
                        wait_for(lambda: snapshot(output)["barrier_time"], 8, "portal Start was not held")
                    if mode == START_HANGS_EOF:
                        mcp.stdin.close()
                        require(mcp.wait(timeout=8) == 0, "unexpected exit status")
                        final = snapshot(output)
                        require(
                            final["pending"] and not final["keys"] and final["clipboard"] == ORIGINAL,
                            "the stopped call went on",
                        )
                        return 0
                    if mode == START_HANGS:
                        client.send(method="notifications/cancelled", params={"requestId": 2})
                        client.tool(4, "press_key", key="Escape")
                        try:
                            queued = client.receive(4, time.monotonic() + 5)
                        except TimeoutError:
                            print("RED: unanswered_portal_start_kept_the_input_queue", file=sys.stderr)
                            return 1
                        final = snapshot(output)
                        require(
                            action_ok(queued) and final["pending"] and final["keys"] == ESCAPE_KEYS,
                            "expected only the queued key",
                        )
                        return 0
                    if mode in CANCELLATION_CASES:
                        cancel_at_barrier(client, control, output, mode)
                    # A cancelled request may have no response; observe cleanup and
                    # serialization through the fixture and a subsequent request.
                    typing = None if mode in CANCELLATION_CASES else client.receive(
                        2, time.monotonic() + (CALL_SECONDS + 20 if mode in LATE_START_MS else 10),
                    )
                    # A typing response follows its cleanup; cancelled requests have none.
                    restored = EXTERNAL if mode == CLIPBOARD_CHANGED else ORIGINAL
                    wait_for(
                        lambda: True if snapshot(output)["clipboard"] == restored else None,
                        5, "previous clipboard text was not restored",
                    )
                    before_probe = snapshot(output)
                    before_probe_events = fixture_events(output)
                    require(not before_probe["pending"], "fixture reply still pending")
                    if mode == "cancel-dispatched":
                        # The queued probe may have run by the time we read the typing reply.
                        expected_keys = PASTE_KEYS + ESCAPE_KEYS
                    else:
                        require(not before_probe["held"], "keys remained held after typing")
                        if mode == PASTE_REPLY_TIMEOUT:
                            require(before_probe["keys"] == SLOW_PASTE_KEYS, "expected one chord and reverse releases")
                        expected_keys = before_probe["keys"] + ESCAPE_KEYS
                        client.tool(4, "press_key", key="Escape")
                    require(action_ok(client.receive(4, time.monotonic() + 8)), "input lock probe failed")
                    after_probe = snapshot(output)
                    require(
                        after_probe["keys"] == expected_keys and not after_probe["held"],
                        "unexpected serialization probe effects",
                    )

    denials = [
        json.loads(line)["command"]
        for line in (output / "denied.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    require("systemctl" in denials, "expected environment hydration shim observation")
    raw_attempts = sorted(RAW_COMMANDS.intersection(denials))
    if mode in REFUSAL_CASES and raw_attempts:
        print(f"RED: unsupported_literal_fallback_attempted {raw_attempts}", file=sys.stderr)
        return 1
    require(not raw_attempts, f"raw command attempted: {denials}")
    if mode == "control":
        if before_probe["field"] != PASTED_FIELD:
            print(f"RED: paste_chord_not_layout_independent {before_probe['keys']}", file=sys.stderr)
            return 1
        require(
            action_ok(typing) and before_probe["keys"] == PASTE_KEYS,
            "uncancelled route did not dispatch one constructed paste",
        )
        return check_settled(fixture_events(output))
    if mode == LATE_SENT:
        events = fixture_events(output)
        message = (action_payload(typing) or {}).get("message", "")
        if before_probe["keys"] != SLOW_PASTE_KEYS or "input may be partial" in message:
            print(f"RED: started_paste_cut {before_probe['keys']} {message}", file=sys.stderr)
            return 1
        check_paste_effect(events, after_probe)
        if action_ok(typing) or "answered a key late" not in message:
            print(f"RED: late_paste_reported_as_plain_success {message}", file=sys.stderr)
            return 1
        called = call_time(output)
        presses = [event["time"] - called for event in events
                   if event["event"] == "keyboard" and event["state"] == 1]
        require(presses[0] < LATEST_START_SECONDS < presses[1],
                f"the first key's reply did not cross the latest start: {presses}")
        releases = [event["time"] - called for event in events
                    if event["event"] == "keyboard" and event["state"] == 0]
        require(releases[0] - presses[1] < REPEAT_DELAY_SECONDS, f"V could repeat: {presses} {releases}")
        require(presses[1] < CALL_SECONDS < releases[-1],
                f"the deadline did not pass while a key was held: {presses} {releases}")
        return check_settled(events)
    if mode == CLIPBOARD_CHANGED:
        events = fixture_events(output)
        writes = [event["value"] for event in events if event["event"] == "clipboard_write"]
        require(
            action_ok(typing) and before_probe["field"] == PASTED_FIELD
            and before_probe["keys"] == PASTE_KEYS,
            "changed-clipboard case did not dispatch one constructed paste",
        )
        if writes != [PREPARED] or after_probe["clipboard"] != EXTERNAL:
            print(f"RED: external_clipboard_change_overwritten {writes}", file=sys.stderr)
            return 1
        return 0
    if mode == EMPTY_TEXT:
        touched = sorted({
            event["event"] for event in before_probe_events
            if event["event"] in {"clipboard_read", "clipboard_write", "create_session", "keyboard"}
        })
        if touched or before_probe["field"] != INITIAL_FIELD:
            print(f"RED: empty_text_reached_input_route {touched} {before_probe['field']}", file=sys.stderr)
            return 1
        action = action_payload(typing)
        require(isinstance(action, dict) and action.get("ok") is True, "expected a no-op success")
        require("No input was sent" in action.get("message", ""), "no-op omitted its outcome")
        return 0
    if mode in REFUSAL_CASES:
        events = fixture_events(output)
        writes = [event["value"] for event in events if event["event"] == "clipboard_write"]
        action = action_payload(typing)
        require(isinstance(action, dict) and action.get("ok") is False, "expected a refusal")
        require(
            not before_probe["keys"] and before_probe["field"] == INITIAL_FIELD,
            "refused request sent keyboard input",
        )
        expected_writes = {"read-error": [], "start-denied": [], "write-error": [PREPARED, ORIGINAL],
                           SLOW_CLEANUP_READ: [PREPARED, ORIGINAL], LATE_REFUSED: [PREPARED, ORIGINAL]}
        require(writes == expected_writes[mode], f"unexpected clipboard writes {writes}")
        require("No input was sent" in action.get("message", ""), "refusal omitted its outcome")
        if mode == LATE_REFUSED:
            require("before dispatch" in action["message"], "expected a deadline refusal")
        if mode == SLOW_CLEANUP_READ:
            require(
                any(event["event"] == "slow_clipboard_read_reply" for event in events),
                "cleanup did not wait for the slow clipboard read",
            )
            require(after_probe["clipboard"] == ORIGINAL, "previous clipboard text was not restored")
            if "could not be restored" in action.get("message", ""):
                print("RED: cleanup_restore_write_starved_by_read", file=sys.stderr)
                return 1
        return 0
    if mode == "cancel-dispatched":
        check_paste_effect(fixture_events(output), after_probe)
        return check_settled(fixture_events(output))
    if mode == PASTE_REPLY_TIMEOUT:
        events = fixture_events(output)
        require(
            sum(event["event"] == "paste_reply_withheld" for event in events) == 1,
            "expected one withheld V reply",
        )
        check_paste_effect(events, after_probe)
        action = action_payload(typing)
        require(isinstance(action, dict) and action.get("ok") is False, "expected a typing error")
        message = action.get("message", "")
        require("RemoteDesktop NotifyKeyboardKeysym timed out" in message, "missing portal timeout")
        if "Some or all paste input may have landed. Inspect the target before retrying." not in message:
            print("RED: applied_paste_error_omitted_uncertainty", file=sys.stderr)
            return 1
        return check_settled(events)
    if mode in START_CASES:
        start_codes = [
            event["code"] for event in fixture_events(output)
            if event["event"] == "start_response_sent"
        ]
        expected = [2, 0] if mode == "cancel-start-denied" else [0]
        require(start_codes[:len(expected)] == expected, "unexpected portal Start responses")
    if mode == "cancel-read":
        require(
            not any(event["event"] == "clipboard_write" for event in fixture_events(output)),
            "cancelled clipboard read caused a clipboard write",
        )
    if before_probe["keys"]:
        print("RED: cancelled_type_text_dispatched_keyboard", file=sys.stderr)
        return 1
    require(
        before_probe["field"] == INITIAL_FIELD,
        "cancelled request changed its target",
    )
    return 0


def main():
    os.umask(0o077)
    if sys.argv[1] == "--serve":
        _, _, address, output, mode = sys.argv
        serve(address, Path(output), mode)
        return 0
    _, binary, output, host_mount, host_pid, host_net, *selection = sys.argv
    require(len(selection) <= 1, "select one paste case")
    mode = selection[0] if selection else "cancel-prepared"
    require(
        mode in CANCELLATION_CASES | REFUSAL_CASES | EXIT_CASES | CLOSED_STDERR_CASES | {
            KEY_REPLY_WITHHELD,
            PASTE_REPLY_TIMEOUT, CLIPBOARD_CHANGED, EMPTY_TEXT, START_HANGS, START_HANGS_EOF, LATE_SENT,
        },
        f"unknown paste case {mode}",
    )
    for kind, host in [("mnt", host_mount), ("pid", host_pid), ("net", host_net)]:
        actual = os.readlink(f"/proc/self/ns/{kind}")
        require(actual != host, f"fixture shares host {kind} namespace")
        append_json(Path(output) / "namespaces.jsonl", {"kind": kind, "host": host, "fixture": actual})
    require(not list(Path("/run").iterdir()), "fixture /run is not empty")
    for endpoint in ("/dev/input", "/dev/uinput", "/tmp/.X11-unix", "/var/run"):
        require(not Path(endpoint).exists(), f"unexpected endpoint {endpoint}")
    control = scenario(binary, Path(output) / "control", "control")
    if control:
        return control
    return scenario(binary, Path(output) / mode, mode)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"FIXTURE ERROR: {error}", file=sys.stderr)
        sys.exit(2)
