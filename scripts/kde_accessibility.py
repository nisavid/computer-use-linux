"""Private KWin/Qt fixture and bounded public MCP observation client."""
import ast
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import unquote

OUT = Path("/out")
PAIRS = (("CulTarget", "TARGET_FIELD"), ("CulDecoy", "DECOY_FIELD"))
# Exit statuses that count as a clean shutdown. The server and the Qt fixtures
# exit 0 or die by SIGTERM's default action (-15). KWin handles SIGTERM itself
# and exits with status 15, so it may exit 0, 15 or -15. Any other status,
# such as a crash, is unclean.
CLEAN_EXIT = {"kwin": (0, 15, -15)}
DEFAULT_CLEAN_EXIT = (0, -15)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def record(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2) + "\n")


def standard_input_identity():
    observed = os.fstat(0)
    expected = os.stat("/dev/null")
    matches = (stat.S_ISCHR(observed.st_mode)
               and observed.st_rdev == expected.st_rdev)
    identity = {
        "fd": 0,
        "proc_link": os.readlink("/proc/self/fd/0"),
        "device": observed.st_dev,
        "inode": observed.st_ino,
        "file_type": stat.S_IFMT(observed.st_mode),
        "rdev_major": os.major(observed.st_rdev),
        "rdev_minor": os.minor(observed.st_rdev),
        "dev_null": {
            "device": expected.st_dev,
            "inode": expected.st_ino,
            "file_type": stat.S_IFMT(expected.st_mode),
            "rdev_major": os.major(expected.st_rdev),
            "rdev_minor": os.minor(expected.st_rdev),
        },
        "matches_dev_null": matches,
    }
    require(matches, "standard input is not /dev/null")
    return identity


def inherited_descriptors():
    # The launcher closes every descriptor above standard error. One that still
    # arrived could be reopened by the executable through /proc, so refuse.
    found = []
    for name in sorted(os.listdir("/proc/self/fd"), key=int):
        try:
            found.append({"fd": int(name), "target": os.readlink("/proc/self/fd/" + name)})
        except OSError:
            continue  # the descriptor that listed the directory, now closed
    found = [item for item in found if item["fd"] > 2]
    require(not found, "inherited descriptors: " + json.dumps(found))
    return found


def isolation():
    standard_input = standard_input_identity()
    descriptors = inherited_descriptors()
    invocation = json.loads(Path("/invocation.json").read_text())
    namespaces = {}
    for name, host in invocation["host_namespaces"].items():
        namespaces[name] = os.readlink("/proc/self/ns/" + name)
        require(namespaces[name] != host, "shared namespace: " + name)
    for name in ("/run/user", "/run/dbus", "/dev/input", "/dev/uinput",
                 "/tmp/.X11-unix", "/run/log/journal", "/var/log/journal"):
        require(not Path(name).exists(), "host endpoint visible: " + name)
    require(not os.environ.get("DISPLAY"), "X11 display inherited")
    require(hashlib.sha256(Path("/cul").read_bytes()).hexdigest()
            == invocation["executable_sha256"], "executable digest changed")
    require(hashlib.sha256(Path("/runner.py").read_bytes()).hexdigest()
            == invocation["runner_sha256"], "runner digest changed")
    return namespaces, standard_input, descriptors


def bus_socket(address):
    require(isinstance(address, str), "missing private bus address")
    match = re.fullmatch(r"unix:path=([^,;]+)(?:,guid=[0-9a-f]+)?", address)
    require(match is not None, "unsupported private bus address")
    endpoint = Path(unquote(match[1]))
    require(endpoint.is_absolute(), "relative private bus socket")
    endpoint = endpoint.resolve(strict=True)
    require(endpoint.is_relative_to("/tmp") and endpoint.is_socket(),
            "missing private bus socket")
    return str(endpoint)


def stop(name, process):
    action = "already-exited"
    if process.poll() is None:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except BrokenPipeError:
                # The child already closed its end; still terminate and reap it.
                pass
        try:
            process.wait(timeout=0.3)
            action = "closed-stdin"
        except subprocess.TimeoutExpired:
            process.terminate()
            action = "terminated"
            try:
                # A cold KWin start once needed more than 1 s to exit after SIGTERM.
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                action = "killed"
    try:
        code = process.wait(timeout=1)
        return {"name": name, "action": action, "returncode": code, "reaped": True}
    except subprocess.TimeoutExpired:
        return {"name": name, "action": action, "reaped": False}


def validate(response, app, marker, foreign):
    result = response["result"]
    require(result.get("isError", False) is False, app + ": MCP tool failed")
    state = result.get("structuredContent")
    require(isinstance(state, dict), app + ": missing structured state")
    require(state.get("app_name_or_bundle_identifier") == app,
            app + ": wrong target identity")
    require("accessibility_error" in state and state["accessibility_error"] is None,
            app + ": extraction failed: " + str(state.get("accessibility_error")))
    require(state.get("tree_scoped") is True, app + ": tree is not scoped")
    require(state.get("accessibility_tree_truncated") is False,
            app + ": tree is incomplete")
    require("screenshot" in state and state["screenshot"] is None,
            app + ": unexpected screenshot")
    content = result.get("content")
    require(isinstance(content, list) and content
            and all(isinstance(block, dict) and block.get("type") == "text"
                    for block in content), app + ": unexpected content blocks")
    for block in content:
        try:
            copy = json.loads(block.get("text"))
        except (TypeError, ValueError):
            copy = None
        # Compare canonical JSON: Python equality would accept true as 1.
        require(json.dumps(copy, sort_keys=True, separators=(",", ":"))
                == json.dumps(state, sort_keys=True, separators=(",", ":")),
                app + ": text copy differs from structured state")
    tree = state.get("accessibility_tree")
    require(isinstance(tree, list) and tree
            and all(isinstance(node, dict) for node in tree), app + ": missing tree")
    count = state.get("accessibility_tree_raw_count")
    require(type(count) is int and count >= len(tree), app + ": invalid raw count")
    nodes = {node.get("index"): node for node in tree}
    require(len(nodes) == len(tree) and all(type(index) is int for index in nodes),
            app + ": invalid node indexes")
    roots = [node for node in tree if node.get("parent_index") is None]
    require(roots and all(node.get("role") == "application"
                         and node.get("name") == app for node in roots),
            app + ": unexpected application root")

    def in_application(node):
        # Follow parent links to a checked root; a dangling or cyclic link fails.
        seen = set()
        while node.get("parent_index") is not None:
            parent = node["parent_index"]
            # Only an integer is an index; False and 0.0 would equal 0.
            if type(parent) is not int or parent in seen or parent not in nodes:
                return False
            seen.add(parent)
            node = nodes[parent]
        return True

    require(any(node.get("name") == marker and isinstance(node.get("text"), dict)
                and node["text"].get("content") == marker
                and node["text"].get("truncated") is False
                and in_application(node) for node in tree),
            app + ": expected field missing")
    require(all(in_application(node) for node in tree),
            app + ": node detached from application root")
    require(foreign not in json.dumps(tree), app + ": foreign marker in tree")


def observe(spawn):
    server = spawn("server", ["/cul", "mcp"], stdin=subprocess.PIPE,
                   stdout=subprocess.PIPE)
    watchdog = threading.Timer(12, server.kill)
    watchdog.start()
    try:
        with (OUT / "mcp.stdin").open("wb") as sent, (
                OUT / "mcp.stdout").open("wb") as received:
            def send(message):
                raw = (json.dumps(message) + "\n").encode()
                sent.write(raw)
                sent.flush()
                server.stdin.write(raw)
                server.stdin.flush()

            def receive(identifier):
                raw = server.stdout.readline(16 * 1024 * 1024 + 1)
                received.write(raw)
                received.flush()
                require(raw.endswith(b"\n") and len(raw) <= 16 * 1024 * 1024,
                        "closed, oversized, or incomplete MCP response")
                response = json.loads(raw)
                require(isinstance(response, dict)
                        and response.get("jsonrpc") == "2.0"
                        and type(response.get("id")) is int
                        and response["id"] == identifier
                        and "error" not in response
                        and isinstance(response.get("result"), dict),
                        "unexpected MCP response")
                return response

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "private-kde-a11y", "version": "1"}}})
            initialized = receive(1)
            record("initialize.json", initialized)
            require(initialized["result"].get("protocolVersion") == "2024-11-05",
                    "unexpected MCP protocol version")
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            responses = []
            for identifier, (app, marker) in enumerate(PAIRS, 2):
                send({"jsonrpc": "2.0", "id": identifier, "method": "tools/call",
                      "params": {"name": "get_app_state", "arguments": {
                          "app_name_or_bundle_identifier": app,
                          "include_screenshot": False}}})
                response = receive(identifier)
                record("result.json" if identifier == 2 else "decoy-result.json",
                       response)
                responses.append(response)
            errors = []
            for index, (app, marker) in enumerate(PAIRS):
                try:
                    validate(responses[index], app, marker, PAIRS[1 - index][1])
                except RuntimeError as error:
                    errors.append(str(error))
            require(not errors, "; ".join(errors))
    finally:
        watchdog.cancel()
        watchdog.join()


def session():
    children = []
    verdict = {"status": "fail", "started_unix": time.time()}
    cleanup = []
    with ExitStack() as files:
        def spawn(name, arguments, **kwargs):
            log = files.enter_context((OUT / (name + ".stderr")).open("wb"))
            if "stdout" not in kwargs:
                kwargs["stdout"] = files.enter_context(
                    (OUT / (name + ".stdout")).open("wb"))
            process = subprocess.Popen(arguments, stderr=log, **kwargs)
            children.append((name, process))
            return process

        def gdbus(name, arguments):
            result = subprocess.run(["/usr/bin/gdbus", "call", "--session",
                                     "--dest", "org.a11y.Bus",
                                     "--object-path", "/org/a11y/bus"] + arguments,
                                    capture_output=True, timeout=5)
            (OUT / (name + ".stdout")).write_bytes(result.stdout)
            (OUT / (name + ".stderr")).write_bytes(result.stderr)
            result.check_returncode()
            return result.stdout.decode()

        try:
            preflight = json.loads((OUT / "preflight.json").read_text())
            namespaces, standard_input, _ = isolation()
            require(preflight.get("namespaces") == namespaces,
                    "isolation changed before private session")
            require(preflight.get("standard_input") == standard_input,
                    "standard input changed before private session")
            runtime = Path(os.environ["XDG_RUNTIME_DIR"])
            require(runtime == Path("/tmp/runtime") and runtime.is_dir()
                    and runtime.stat().st_mode & 0o077 == 0, "unsafe runtime")
            session_endpoint = bus_socket(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            kwin = spawn("kwin", ["/usr/bin/kwin_wayland", "--virtual",
                                  "--socket", "wayland-cul", "--no-lockscreen",
                                  "--no-global-shortcuts", "--no-kactivities"])
            display = runtime / "wayland-cul"
            for _ in range(50):
                if display.is_socket():
                    break
                require(kwin.poll() is None, "KWin exited before display readiness")
                time.sleep(0.1)
            require(display.is_socket(), "private Wayland socket unavailable")
            gdbus("a11y-setup", ["--method", "org.freedesktop.DBus.Properties.Set",
                                "org.a11y.Status", "IsEnabled", "<true>"])
            enabled = gdbus("a11y-status", [
                "--method", "org.freedesktop.DBus.Properties.Get",
                "org.a11y.Status", "IsEnabled"]).strip()
            require(enabled == "(<true>,)", "accessibility status not enabled")
            answer = ast.literal_eval(gdbus(
                "a11y-address", ["--method", "org.a11y.Bus.GetAddress"]).strip())
            require(isinstance(answer, tuple) and len(answer) == 1,
                    "invalid accessibility bus response")
            accessibility_endpoint = bus_socket(answer[0])
            os.environ.update(WAYLAND_DISPLAY="wayland-cul", QT_QPA_PLATFORM="wayland",
                              AT_SPI_BUS_ADDRESS=answer[0])
            preflight.update(
                session_socket=session_endpoint, wayland_socket=str(display),
                accessibility_socket=accessibility_endpoint,
                org_a11y_status_is_enabled=True,
                atspi_dbus_implementation=os.environ["ATSPI_DBUS_IMPLEMENTATION"],
                qt_linux_accessibility_always_on=
                    os.environ["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"],
                kwin_sha256=hashlib.sha256(
                    Path("/usr/bin/kwin_wayland").read_bytes()).hexdigest())
            record("preflight.json", preflight)
            for app, marker in PAIRS:
                spawn(app, ["/usr/bin/python3", "-I", "-B", "/runner.py",
                            "target", app, marker])
            time.sleep(2)
            require(all(process.poll() is None for _, process in children),
                    "fixture exited before observation")
            observe(spawn)
            require(all(process.poll() is None for name, process in children
                        if name != "server"), "fixture exited during observation")
            verdict["status"] = "pass"
        except Exception as error:
            verdict["error"] = str(error)
        finally:
            for name, process in reversed(children):
                try:
                    cleanup.append(stop(name, process))
                except Exception as error:
                    cleanup.append({"name": name, "reaped": False, "error": str(error)})
            unclean = [item["name"] for item in cleanup
                       if not item["reaped"] or item.get("action") == "killed"
                       or item.get("returncode") not in CLEAN_EXIT.get(item["name"], DEFAULT_CLEAN_EXIT)]
            if unclean:
                verdict.update(status="fail",
                               cleanup_error="child shutdown incomplete: " + ", ".join(unclean))
            record("children-cleanup.json", cleanup)
            verdict["finished_unix"] = time.time()
            record("assertions.json", verdict)
    return 0 if verdict["status"] == "pass" else 1


def target():
    from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR, QTimer
    from PyQt6.QtWidgets import QApplication, QLineEdit
    app = QApplication(sys.argv)
    app.setApplicationName(sys.argv[2])
    field = QLineEdit(sys.argv[3])
    field.setAccessibleName(sys.argv[3])
    field.setWindowTitle(sys.argv[2])
    field.show()
    print(json.dumps({"shown": sys.argv[2], "marker": sys.argv[3],
                      "qt_version": QT_VERSION_STR, "pyqt_version": PYQT_VERSION_STR}),
          flush=True)
    QTimer.singleShot(18000, app.quit)
    return app.exec()


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["session"]:
        return session()
    if len(sys.argv) == 4 and sys.argv[1] == "target":
        return target()
    require(len(sys.argv) == 1, "unexpected runner arguments")
    namespaces, standard_input, descriptors = isolation()
    record("preflight.json", {
        "namespaces": namespaces,
        "standard_input": standard_input,
        "inherited_descriptors": descriptors,
    })
    for name in ("runtime", "config", "cache", "data", "state"):
        Path("/tmp", name).mkdir(mode=0o700)
    os.environ.update(
        HOME="/tmp", XDG_RUNTIME_DIR="/tmp/runtime", XDG_CONFIG_HOME="/tmp/config",
        XDG_CACHE_HOME="/tmp/cache", XDG_DATA_HOME="/tmp/data",
        XDG_STATE_HOME="/tmp/state", XDG_CURRENT_DESKTOP="KDE",
        XDG_SESSION_DESKTOP="KDE", XDG_SESSION_TYPE="wayland",
        LIBGL_ALWAYS_SOFTWARE="1", QT_LINUX_ACCESSIBILITY_ALWAYS_ON="1",
        ATSPI_DBUS_IMPLEMENTATION="dbus-daemon",
        DBUS_SYSTEM_BUS_ADDRESS="unix:path=/tmp/runtime/no-system-bus")
    result = subprocess.run(["/usr/bin/dbus-run-session", "--", "/usr/bin/python3",
                             "-I", "-B", "/runner.py", "session"])
    record("session-exit.json", {"returncode": result.returncode})
    return result.returncode if result.returncode >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
