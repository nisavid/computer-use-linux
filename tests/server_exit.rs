//! How the stdio server ends while a call is in flight. A fake xdotool stands
//! in for the input program, and the server cannot find the desktop that runs
//! the test, so no input is sent.

use serde_json::json;
use std::{
    fs,
    io::Write,
    os::unix::{fs::PermissionsExt, process::ExitStatusExt},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, ExitStatus, Stdio},
    sync::atomic::{AtomicU32, Ordering},
    thread::sleep,
    time::{Duration, Instant},
};

const WAIT: Duration = Duration::from_secs(8);

struct Server {
    child: Child,
    stdin: Option<ChildStdin>,
    dir: PathBuf,
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = fs::remove_dir_all(&self.dir);
    }
}

impl Server {
    /// The fake xdotool records its arguments and its pid. Pressing a key hangs.
    ///
    /// The server looks for a desktop in its parents' environment, systemd, and
    /// /run/user, but keeps what is already set. So every variable that it looks
    /// for names something that does not exist. An X11 session with a display
    /// selects xdotool and rules out the portal, wtype, and WAYLAND_DISPLAY. A
    /// fallback to ydotool finds a fake that fails and shows up in `calls`.
    fn start() -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let dir = std::env::temp_dir().join(format!(
            "cul-server-exit-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&dir).unwrap();
        write_program(
            &dir.join("xdotool"),
            "echo \"$*\" >> \"${0%/*}/calls\"\n\
             [ \"$1\" = key ] || exit 0\nprintf %s $$ > \"${0%/*}/pid\"\nexec sleep 60\n",
        );
        for name in ["ydotool", "wtype"] {
            write_program(
                &dir.join(name),
                "echo \"${0##*/} $*\" >> \"${0%/*}/calls\"\nexit 1\n",
            );
        }
        let missing = dir.join("missing");
        let mut child = Command::new(env!("CARGO_BIN_EXE_computer-use-linux"))
            .arg("mcp")
            .env_clear()
            .env("PATH", format!("{}:/usr/bin:/bin", dir.display()))
            .env("HOME", &dir)
            .env("XDG_RUNTIME_DIR", &dir)
            .env("XDG_SESSION_TYPE", "x11")
            .env("DISPLAY", missing.join("display"))
            .env("XAUTHORITY", missing.join("xauthority"))
            .env("YDOTOOL_SOCKET", missing.join("ydotool"))
            .env(
                "DBUS_SESSION_BUS_ADDRESS",
                format!("unix:path={}", missing.join("bus").display()),
            )
            .env("XDG_CURRENT_DESKTOP", "none")
            .env("XDG_SESSION_DESKTOP", "none")
            .env("DESKTOP_SESSION", "none")
            .env("HYPRLAND_INSTANCE_SIGNATURE", "none")
            .env("COMPUTER_USE_LINUX_FORCE_XDOTOOL_KEYBOARD", "1")
            .env("COMPUTER_USE_LINUX_ENABLE_SHELL", "1")
            .env("COMPUTER_USE_LINUX_SCREENSHOT_BACKEND", "gnome-screenshot")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let stdin = child.stdin.take();
        let mut server = Self { child, stdin, dir };
        server.send(
            json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "exit-test", "version": "0"}
            }}),
        );
        server.send(json!({"jsonrpc": "2.0", "method": "notifications/initialized"}));
        server
    }

    fn send(&mut self, message: serde_json::Value) {
        writeln!(self.stdin.as_mut().unwrap(), "{message}").unwrap();
    }

    fn call(&mut self, id: u32, tool: &str, arguments: serde_json::Value) {
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}));
    }

    /// Start a key press that hangs, with another queued behind it. Returns the
    /// pid of the fake xdotool.
    fn press_keys(&mut self) -> u32 {
        self.call(2, "press_key", json!({"key": "ctrl+l"}));
        self.call(3, "press_key", json!({"key": "ctrl+w"}));
        wait_for_pid(&self.dir.join("pid"))
    }

    /// Call `tool`, whose helper program `name` is a fake that hangs. Returns
    /// the fake's pid.
    fn hang_helper(&mut self, tool: &str, name: &str) -> u32 {
        let program = self.dir.join(name);
        let pid = self.dir.join("helper-pid");
        write_program(
            &program,
            &format!("printf %s $$ > '{}'\nexec sleep 60\n", pid.display()),
        );
        self.call(2, tool, json!({}));
        wait_for_pid(&pid)
    }

    fn signal(&self, signal: i32) {
        // SAFETY: signals only the child that this test started.
        assert_eq!(unsafe { libc::kill(self.child.id() as i32, signal) }, 0);
    }

    fn wait(&mut self) -> ExitStatus {
        let deadline = Instant::now() + WAIT;
        loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                return status;
            }
            assert!(Instant::now() < deadline, "the server did not exit");
            sleep(Duration::from_millis(10));
        }
    }

    fn assert_released_once(&self, pid: u32) {
        assert_eq!(
            fs::read_to_string(self.dir.join("calls")).unwrap(),
            "key --clearmodifiers ctrl+l\nkeyup ctrl+l\n"
        );
        assert!(!is_running(pid), "the input program outlived the server");
    }
}

fn write_program(path: &Path, script: &str) {
    fs::write(path, format!("#!/bin/sh\n{script}")).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
}

fn wait_for_pid(path: &Path) -> u32 {
    let deadline = Instant::now() + WAIT;
    loop {
        let pid = fs::read_to_string(path).unwrap_or_default().trim().parse();
        if let Ok(pid) = pid {
            return pid;
        }
        assert!(Instant::now() < deadline, "no pid in {}", path.display());
        sleep(Duration::from_millis(10));
    }
}

/// Whether `pid` still executes. A zombie that waits for its new parent does not.
fn is_running(pid: u32) -> bool {
    fs::read_to_string(format!("/proc/{pid}/stat"))
        .is_ok_and(|stat| !stat.rsplit(')').next().unwrap().starts_with(" Z"))
}

#[test]
fn a_signal_releases_the_keys_and_then_ends_the_server() {
    for signal in [libc::SIGTERM, libc::SIGINT] {
        let mut server = Server::start();
        let pid = server.press_keys();
        server.signal(signal);
        assert_eq!(server.wait().signal(), Some(signal));
        server.assert_released_once(pid);
    }
}

#[test]
fn a_closed_stdin_cancels_the_running_and_the_queued_call() {
    let mut server = Server::start();
    let pid = server.press_keys();
    drop(server.stdin.take());
    assert_eq!(server.wait().code(), Some(0));
    server.assert_released_once(pid);
}

#[test]
fn a_signal_right_after_a_closed_stdin_still_releases_the_keys() {
    let mut server = Server::start();
    let pid = server.press_keys();
    drop(server.stdin.take());
    server.signal(libc::SIGTERM);
    // Which of the two the server notices last decides its exit status.
    server.wait();
    server.assert_released_once(pid);
}

#[test]
fn a_signal_ends_an_idle_server_and_kills_a_running_shell_command() {
    let mut server = Server::start();
    let pid_file = server.dir.join("shell-pid");
    let command = format!("printf %s $$ > '{}'; exec sleep 60", pid_file.display());
    server.call(2, "run_shell", json!({"command": command}));
    let pid = wait_for_pid(&pid_file);
    server.signal(libc::SIGTERM);
    assert_eq!(server.wait().signal(), Some(libc::SIGTERM));
    let deadline = Instant::now() + WAIT;
    while is_running(pid) {
        assert!(Instant::now() < deadline, "the command outlived the server");
        sleep(Duration::from_millis(10));
    }
}

#[test]
fn an_exit_leaves_no_hung_probe_or_screenshot_program() {
    for (tool, name) in [
        ("doctor", "gnome-shell"),
        ("screenshot", "gnome-screenshot"),
    ] {
        for signal in [Some(libc::SIGTERM), None] {
            let mut server = Server::start();
            let pid = server.hang_helper(tool, name);
            match signal {
                Some(signal) => server.signal(signal),
                None => drop(server.stdin.take()),
            }
            server.wait();
            let deadline = Instant::now() + Duration::from_secs(1);
            while is_running(pid) {
                assert!(Instant::now() < deadline, "{name} outlived the server");
                sleep(Duration::from_millis(10));
            }
        }
    }
}
