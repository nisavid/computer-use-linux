#!/usr/bin/env python3
"""Exercise the private KDE harness through its executable/output arguments."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pty
import signal
import stat
import subprocess
import sys
import time

FAKE = r'''#!/usr/bin/python3
import ast
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.parse import unquote

CASE = @CASE@
HOST_NS = @HOST_NS@
SENTINEL = @SENTINEL@
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

def plant(name):
    # Put an entry at /out/<name> that a host-side write must never use.
    path = "/out/" + name
    if CASE == "out-links":
        os.symlink(SENTINEL, path)
    elif CASE == "out-fifos":
        os.mkfifo(path)
    else:
        os.mkdir(path)

def socket_address(address):
    match = re.fullmatch(r"unix:path=([^,;]+)(?:,guid=[0-9a-f]+)?", address)
    assert match, "unsupported private bus address"
    endpoint = Path(unquote(match[1]))
    assert endpoint.is_absolute() and endpoint.is_socket(), "missing bus socket"

def node(index, name, text=None):
    return {
        "index": index, "parent_index": None if index == 0 else 0,
        "depth": 0 if index == 0 else 1,
        "object_ref": ":1.4/org/a11y/atspi/accessible/" + str(index),
        "role": "application" if index == 0 else "text",
        "name": name, "description": None, "child_count": 1 if index == 0 else 0,
        "bounds": None, "states": ["enabled", "visible"], "actions": [],
        "value": None, "supports_editable_text": index != 0,
        "text": None if text is None else {
            "content": text, "character_count": len(text), "caret_offset": 0,
            "truncated": False, "selections": [],
        },
    }

def serve():
    assert sys.argv[1:] == ["mcp"], "expected public MCP entry point"
    for name, host in HOST_NS.items():
        assert os.readlink("/proc/self/ns/" + name) != host, name + " is shared"
    for path in ("/run/user", "/dev/input", "/dev/uinput", "/tmp/.X11-unix"):
        assert not Path(path).exists(), "host endpoint visible: " + path
    assert not os.environ.get("DISPLAY"), "X11 display inherited"
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    assert runtime.is_absolute() and runtime.stat().st_mode & 0o077 == 0
    display = Path(os.environ["WAYLAND_DISPLAY"])
    assert (display if display.is_absolute() else runtime / display).is_socket()
    socket_address(os.environ["DBUS_SESSION_BUS_ADDRESS"])
    bus = subprocess.run(
        ["gdbus", "call", "--session", "--dest", "org.a11y.Bus",
         "--object-path", "/org/a11y/bus", "--method", "org.a11y.Bus.GetAddress"],
        check=True, capture_output=True, text=True, timeout=5)
    socket_address(ast.literal_eval(bus.stdout.strip())[0])
    print("PRIVATE_READY " + CASE, file=sys.stderr, flush=True)
    if CASE == "hangup":
        # Hold the sandbox open until the control has sent the hangup and then
        # writes this file. The harness is still waiting for the first
        # response, so none of its stop paths is running. The fake's own
        # 8-second deadline bounds this wait; the harness's 12-second
        # watchdog is the later limit.
        release = Path("/out/hangup-release")
        deadline = time.monotonic() + 8
        while not release.is_file():
            assert time.monotonic() < deadline, "hangup release never written"
            time.sleep(0.05)
    if CASE in ("out-links", "out-fifos", "out-dirs"):
        # The host keeps exit, cleanup.json and run.log outside /out; take
        # those names inside /out and try to reach the parent directory.
        for name in ("exit", "cleanup.json", "run.log"):
            plant(name)
        try:
            Path("/out/../exit").write_text("ESCAPED\n")
        except OSError:
            pass
        print("PLANTED " + CASE, file=sys.stderr, flush=True)
    if CASE == "leaked-fd":
        # The caller passed the launcher a descriptor for the directory holding
        # SENTINEL. Write SENTINEL through any process in the sandbox that holds it.
        reached = 0
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                descriptors = os.listdir("/proc/" + pid + "/fd")
            except OSError:
                continue
            for fd in descriptors:
                path = "/proc/" + pid + "/fd/" + fd + "/" + os.path.basename(SENTINEL)
                try:
                    with open(path, "w") as target:
                        target.write("FORGED\n")
                    reached += 1
                except OSError:
                    pass
        print("PROBED " + CASE + " " + str(reached), file=sys.stderr, flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "notifications/initialized":
            assert "id" not in request
            continue
        if method == "initialize":
            result = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "controlled-a11y", "version": "1"},
            }
        elif method == "tools/call":
            params = request["params"]
            assert params["name"] == "get_app_state", "unexpected tool"
            args = params["arguments"]
            assert args["include_screenshot"] is False, "screenshot requested"
            app = args["app_name_or_bundle_identifier"]
            assert app in ("CulTarget", "CulDecoy"), "unexpected target"
            field = "TARGET_FIELD" if app == "CulTarget" else "DECOY_FIELD"
            state = {
                "app_name_or_bundle_identifier": app,
                "accessibility_error": None, "tree_scoped": True,
                "accessibility_tree_truncated": False,
                "accessibility_tree": [node(0, app), node(1, field, field)],
                "screenshot": None, "screenshot_error": None,
                "backend": "linux-atspi", "message": "Controlled accessibility response",
                "window_context": None, "window_error": None,
                "window_permissions_hint": None,
                "readiness": {
                    "can_register_mcp_tools": True, "can_build_accessibility_tree": True,
                    "can_query_windows": True, "can_focus_apps": True,
                    "can_focus_windows": True, "can_send_development_input": False,
                    "can_capture_screenshots": False, "recommended_next_step": "",
                    "blockers": [],
                },
            }
            if app == "CulTarget":
                if CASE == "extraction-failed":
                    state.update(accessibility_error="AT-SPI connection refused",
                                 accessibility_tree=[], tree_scoped=False)
                elif CASE == "wrong-target":
                    state["app_name_or_bundle_identifier"] = "CulDecoy"
                    state["accessibility_tree"][0]["name"] = "CulDecoy"
                elif CASE == "foreign-field":
                    state["accessibility_tree"].append(
                        node(2, "Other field", "DECOY_FIELD"))
                    state["accessibility_tree"][0]["child_count"] = 2
                elif CASE == "detached-field":
                    state["accessibility_tree"][1]["parent_index"] = 99
            state["accessibility_tree_raw_count"] = len(state["accessibility_tree"])
            text_state = state
            if app == "CulTarget" and CASE == "text-copy":
                # Only the text copy carries the other fixture's field.
                text_state = dict(state, accessibility_tree=state["accessibility_tree"]
                                  + [node(2, "Other field", "DECOY_FIELD")])
            result = {
                "isError": False, "structuredContent": state,
                "content": [{"type": "text", "text": json.dumps(text_state)}],
            }
        else:
            raise AssertionError("unexpected MCP method: " + method)
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                              "result": result}), flush=True)
            if method == "tools/call":
                print("SERVED " + CASE + " " + app, file=sys.stderr, flush=True)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
    if CASE == "shutdown-crash":
        # The harness closed stdin and is shutting down: make the target
        # fixture die abnormally before the harness stops it.
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if argv[4:6] == [b"target", b"CulTarget"]:
                os.kill(int(entry.name), signal.SIGKILL)
                print("CRASHED CulTarget", file=sys.stderr, flush=True)

status = 0
try:
    serve()
except Exception as error:
    print("FIXTURE_ERROR " + repr(error), file=sys.stderr, flush=True)
    status = 97
finally:
    print("FAKE_EXIT " + str(status), file=sys.stderr, flush=True)
sys.exit(status)
'''


def descriptor_identity(fd):
    value = os.fstat(fd)
    return {
        "device": value.st_dev,
        "inode": value.st_ino,
        "file_type": stat.S_IFMT(value.st_mode),
        "rdev_major": os.major(value.st_rdev),
        "rdev_minor": os.minor(value.st_rdev),
    }


@contextmanager
def synthetic_stdin(kind):
    if kind == "pipe":
        read_fd, peer_fd = os.pipe()
    elif kind == "pty":
        peer_fd, read_fd = pty.openpty()
    else:
        raise AssertionError("unsupported synthetic stdin: " + kind)
    try:
        os.write(peer_fd, ("SYNTHETIC_" + kind.upper() + "_SENTINEL\n").encode())
        yield read_fd, descriptor_identity(read_fd)
    finally:
        os.close(read_fd)
        os.close(peer_fd)


def check_rejection_before_spawn(root, runner):
    directory = root / "stdin-rejection"
    directory.mkdir(mode=0o700)
    marker = directory / "spawned"
    program = r'''
import importlib.util
from pathlib import Path
import sys

runner, marker = sys.argv[1:]
spec = importlib.util.spec_from_file_location("kde_accessibility", runner)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
def forbidden(*_args, **_kwargs):
    Path(marker).write_text("spawned\n")
    raise AssertionError("session spawn reached")
module.subprocess.run = forbidden
sys.argv = [runner]
module.main()
'''
    command = [sys.executable, "-I", "-B", "-c", program,
               str(runner), str(marker)]
    (directory / "command.json").write_text(json.dumps(command) + "\n")
    with synthetic_stdin("pipe") as (input_fd, identity), (
            directory / "stdout").open("wb") as out, (
            directory / "stderr").open("wb") as err:
        (directory / "stdin.json").write_text(
            json.dumps(identity, indent=2) + "\n")
        process = subprocess.run(command, stdin=input_fd, stdout=out, stderr=err)
    (directory / "exit").write_text(str(process.returncode) + "\n")
    error = (directory / "stderr").read_text()
    assert process.returncode != 0, "synthetic stdin was not rejected"
    assert "standard input is not /dev/null" in error, error
    assert not marker.exists(), "session spawn hook was reached after rejection"
    return {"case": "stdin-rejection", "exit": process.returncode,
            "error": "standard input is not /dev/null"}


def load_runner(runner):
    spec = importlib.util.spec_from_file_location("kde_accessibility", runner)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def checked_node(index, name, parent, text=None):
    return {
        "index": index, "parent_index": parent, "role": "text", "name": name,
        "text": None if text is None else {
            "content": text, "character_count": len(text), "caret_offset": 0,
            "truncated": False, "selections": [],
        },
    }


def checked_response(nodes, copy_edit=None, indent=None):
    # A scoped state for CulTarget; nodes follow the application root, and the
    # text copy is serialized separately so it can differ from the state.
    tree = [{"index": 0, "parent_index": None, "role": "application",
             "name": "CulTarget", "text": None}] + nodes
    state = {
        "app_name_or_bundle_identifier": "CulTarget",
        "accessibility_error": None, "tree_scoped": True,
        "accessibility_tree_truncated": False, "accessibility_tree": tree,
        "accessibility_tree_raw_count": len(tree), "screenshot": None,
    }
    copy = json.loads(json.dumps(state))
    if copy_edit:
        copy_edit(copy)
    return {"result": {
        "isError": False, "structuredContent": state,
        "content": [{"type": "text", "text": json.dumps(
            copy, indent=indent, sort_keys=indent is not None)}]}}


def check_validation(root, runner):
    directory = root / "validate-direct"
    directory.mkdir(mode=0o700)
    validate = load_runner(runner).validate
    field = [checked_node(1, "TARGET_FIELD", 0, "TARGET_FIELD")]

    def with_extra(node):
        return field + [node]

    def set_value(key, value):
        return lambda state: state.__setitem__(key, value)

    marker_parent = lambda value: [checked_node(1, "TARGET_FIELD", value,
                                                "TARGET_FIELD")]
    detached = "CulTarget: node detached from application root"
    missing = "CulTarget: expected field missing"
    differs = "CulTarget: text copy differs from structured state"
    # Each case is (name, response, expected error or None for accepted).
    table = (
        ("accepts-scoped-tree", checked_response(field), None),
        ("accepts-reordered-spaced-copy",
         checked_response(field, indent=4), None),
        ("accepts-nested-marker-chain", checked_response([
            checked_node(1, "group", 0), checked_node(2, "inner", 1),
            checked_node(3, "TARGET_FIELD", 2, "TARGET_FIELD")]), None),
        ("copy-true-as-1", checked_response(
            field, copy_edit=set_value("tree_scoped", 1)), differs),
        ("copy-false-as-0", checked_response(
            field, copy_edit=set_value("accessibility_tree_truncated", 0)),
         differs),
        ("marker-parent-false", checked_response(marker_parent(False)), missing),
        ("marker-parent-float", checked_response(marker_parent(0.0)), missing),
        ("other-node-self-parent", checked_response(
            with_extra(checked_node(2, "Other", 2))), detached),
        ("other-node-missing-parent", checked_response(
            with_extra(checked_node(2, "Other", 99))), detached),
        ("other-node-parent-false", checked_response(
            with_extra(checked_node(2, "Other", False))), detached),
    )
    results = []
    for name, response, expected in table:
        try:
            validate(response, "CulTarget", "TARGET_FIELD", "DECOY_FIELD")
            error = None
        except RuntimeError as failure:
            error = str(failure)
        assert error == expected, (
            f"validate-direct {name}: expected {expected!r}, observed {error!r}")
        results.append({"name": name, "error": error})
    (directory / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    return {"case": "validate-direct", "checked": len(results)}


def check_stop_after_stdin_hangup(root, runner):
    # A child that closed its end of standard input and keeps running makes the
    # parent's flush and then close raise BrokenPipeError; stop() must still
    # terminate and reap it.
    directory = root / "stop-broken-pipe"
    directory.mkdir(mode=0o700)
    stop = load_runner(runner).stop
    process = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c",
         "import os, sys, time\nos.close(0)\nprint('ready', flush=True)\n"
         "time.sleep(60)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline() == b"ready\n", "child did not close stdin"
        process.stdin.write(b"pending\n")
        try:
            process.stdin.flush()
        except BrokenPipeError:
            pass
        else:
            raise AssertionError("flush into a closed pipe did not fail")
        outcome = stop("child", process)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()
    (directory / "outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
    assert outcome.get("reaped") is True and outcome.get("action") == "terminated", (
        f"stop-broken-pipe: observed {outcome!r}")
    return {"case": "stop-broken-pipe", "outcome": outcome}


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: kde_accessibility_harness_test.py NEW_EVIDENCE_DIRECTORY")
    root = Path(sys.argv[1]).resolve()
    root.mkdir(mode=0o700)
    harness = Path(__file__).resolve().parents[1] / "scripts/kde_accessibility_test.sh"
    if not harness.is_file():
        raise AssertionError("harness entry point missing; behavior unobserved")
    runner = harness.with_name("kde_accessibility.py")
    cases = [check_rejection_before_spawn(root, runner),
             check_validation(root, runner),
             check_stop_after_stdin_hangup(root, runner)]
    namespaces = {
        name: os.readlink("/proc/self/ns/" + name)
        for name in ("user", "mnt", "pid", "net", "ipc")
    }
    # Each case names the harness verdict it must produce: the observation
    # error and the cleanup error. A failing case must fail for its own reason,
    # so an unrelated failure cannot stand in for it.
    for case, response_case, expected, expected_cleanup, stdin_kind in (
        ("scoped-pair", "scoped-pair", None, None, "pipe"),
        ("scoped-pair-pty", "scoped-pair", None, None, "pty"),
        ("extraction-failed", "extraction-failed",
         "CulTarget: extraction failed: AT-SPI connection refused", None, "pipe"),
        ("wrong-target", "wrong-target", "CulTarget: wrong target identity", None, "pipe"),
        ("foreign-field", "foreign-field", "CulTarget: foreign marker in tree", None,
         "pipe"),
        ("detached-field", "detached-field", "CulTarget: expected field missing", None,
         "pipe"),
        ("text-copy", "text-copy", "CulTarget: text copy differs from structured state",
         None, "pipe"),
        ("shutdown-crash", "shutdown-crash", None,
         "child shutdown incomplete: CulTarget", "pipe"),
        ("out-links", "out-links", None, None, "pipe"),
        ("out-fifos", "out-fifos", None, None, "pipe"),
        ("out-dirs", "out-dirs", None, None, "pipe"),
        ("hangup", "hangup", None, None, "pipe"),
        ("leaked-fd", "leaked-fd", None, None, "pipe"),
    ):
        directory = root / case
        directory.mkdir(mode=0o700)
        # A host file outside the evidence directory that no case may change.
        sentinel = directory / "sentinel"
        sentinel.write_text("SENTINEL " + case + "\n")
        fake = directory / "fake-mcp"
        fake.write_text(
            FAKE.replace("@CASE@", repr(response_case)).replace(
                "@HOST_NS@", repr(namespaces)).replace("@SENTINEL@", repr(str(sentinel))))
        fake.chmod(0o700)
        evidence = directory / "harness"
        session = evidence / "session"
        command = ["bash", str(harness), str(fake), str(evidence)]
        (directory / "command.json").write_text(json.dumps(command) + "\n")
        environment = os.environ.copy()
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
                    "AT_SPI_BUS_ADDRESS", "XDG_RUNTIME_DIR", "SESSION_MANAGER"):
            environment.pop(key, None)
        with synthetic_stdin(stdin_kind) as (input_fd, input_identity), (
                directory / "stdout").open("wb") as out, (
                directory / "stderr").open("wb") as err:
            (directory / "stdin.json").write_text(
                json.dumps(input_identity, indent=2) + "\n")
            # A descriptor the caller leaves open must not reach the sandbox.
            leaked = (os.open(directory, os.O_RDONLY | os.O_DIRECTORY),) if (
                case == "leaked-fd") else ()
            process = subprocess.Popen(
                command, stdin=input_fd, stdout=out, stderr=err, env=environment,
                start_new_session=True, pass_fds=leaked)
            for fd in leaked:
                os.close(fd)
            try:
                if case == "hangup":
                    # Hang up the launcher while its sandbox is running. The
                    # fake holds the sandbox open until the release below.
                    log_path = session / "server.stderr"
                    for _ in range(600):
                        if log_path.is_file() and "PRIVATE_READY" in log_path.read_text():
                            break
                        time.sleep(0.1)
                    process.send_signal(signal.SIGHUP)
                    # Only now may the sandbox continue and end; the launcher
                    # defers the hangup until it does.
                    (session / "hangup-release").write_text("released\n")
                code = process.wait(timeout=70)
            except subprocess.TimeoutExpired:
                code = 124
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        (directory / "exit").write_text(str(code) + "\n")
        preflight_path = session / "preflight.json"
        assert preflight_path.is_file(), case + ": preflight evidence missing"
        standard_input = json.loads(preflight_path.read_text()).get("standard_input")
        assert standard_input and standard_input.get("matches_dev_null") is True, (
            case + ": sandbox did not observe /dev/null on standard input")
        observed = {
            key: standard_input[key]
            for key in ("device", "inode", "file_type", "rdev_major", "rdev_minor")
        }
        assert observed != input_identity, case + ": caller stdin crossed the boundary"
        assert json.loads(preflight_path.read_text()).get("inherited_descriptors") == [], (
            case + ": an inherited descriptor reached the sandbox")
        log_path = session / "server.stderr"
        log = log_path.read_text() if log_path.is_file() else ""
        assert "PRIVATE_READY " + response_case in log, (
            case + ": private prerequisites unproved; no behavioral result")
        assert "SERVED " + response_case + " CulTarget" in log, (
            case + ": controlled target response was not supplied")
        assert "FAKE_EXIT 0" in log and "FIXTURE_ERROR" not in log, (
            case + ": fake MCP did not finish successfully")
        verdict_path = session / "assertions.json"
        assert verdict_path.is_file(), case + ": harness verdict missing"
        verdict = json.loads(verdict_path.read_text())
        assert verdict.get("cleanup_error") == expected_cleanup, (
            f"{case}: expected cleanup {expected_cleanup!r}, observed "
            f"{verdict.get('cleanup_error')!r}; see {directory}")
        if expected_cleanup is not None:
            assert "CRASHED CulTarget" in log, case + ": fixture crash was not injected"
        if expected is None:
            # Both trees validated; only an unclean shutdown may fail the case,
            # and a hangup is reported once the sandbox command has ended.
            want = (0, "pass") if expected_cleanup is None else (1, "fail")
            if case == "hangup":
                want = (129, "pass")
            assert (code, verdict.get("status"), verdict.get("error")) == (*want, None), (
                f"{case}: expected {want[1]} without an observation error, observed "
                f"exit {code} {verdict!r}; see {directory}")
            assert "SERVED " + response_case + " CulDecoy" in log, (
                case + ": decoy was not queried")
        else:
            assert (code, verdict.get("status"), verdict.get("error")) == (
                1, "fail", expected), (
                f"{case}: expected failure {expected!r}, observed exit {code} "
                f"{verdict!r}; see {directory}")
        assert sentinel.read_text() == "SENTINEL " + case + "\n", (
            case + ": a host file outside the evidence directory changed")
        if response_case in ("out-links", "out-fifos", "out-dirs"):
            assert "PLANTED " + response_case in log, case + ": entries were not planted"
        if response_case == "leaked-fd":
            assert "PROBED leaked-fd 0" in log, case + ": a leaked descriptor was reachable"
        # The host writes these after the sandbox command ends, outside /out.
        for name in ("exit", "cleanup.json"):
            path = evidence / name
            assert path.is_file() and not path.is_symlink(), (
                f"{case}: {name} is not a regular file; see {directory}")
            assert path.stat().st_mtime_ns >= verdict_path.stat().st_mtime_ns, (
                f"{case}: {name} was written before the sandbox finished")
        assert (evidence / "exit").read_text() == str(code) + "\n", (
            case + ": recorded exit differs from the harness exit")
        assert json.loads((evidence / "cleanup.json").read_text()) == {
            "sandbox_command_reaped": True, "exit": code}, (
            case + ": cleanup record differs from the harness exit")
        (directory / "assertions-passed").write_text(str(code) + "\n")
        cases.append({"case": case, "response_case": response_case,
                      "stdin": stdin_kind, "harness_exit": code,
                      "status": verdict["status"], "error": verdict.get("error"),
                      "cleanup_error": verdict.get("cleanup_error")})
    # Written only after every case's assertions return. A case's exit file is
    # written before its assertions, so it cannot prove the control completed.
    (root / "completion.json").write_text(json.dumps({
        "status": "pass",
        "cases": cases,
        "sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (Path(__file__).resolve(), harness, runner)
        },
    }, indent=2) + "\n")
    print("PASS: stdin is isolated; harness accepts scoped trees and rejects "
          "failed or mixed observations, unclean shutdowns and leaked descriptors")


if __name__ == "__main__":
    main()
