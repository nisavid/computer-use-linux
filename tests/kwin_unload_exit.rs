//! A KWin window query returns before its temporary script is unloaded. Before
//! the program exits, it waits until KWin has unloaded the script, or until the
//! unload is given up after 1 s. The fake KWin here does unload, after 0.5 s. It
//! serves a private bus, and the program cannot find the desktop that runs the
//! test.

use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader},
    os::unix::process::ExitStatusExt,
    path::PathBuf,
    process::{Child, Stdio},
    sync::{
        atomic::{AtomicU32, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt},
    process::Command,
    time::{sleep, timeout},
};

const WAIT: Duration = Duration::from_secs(8);
/// How long the fake KWin takes to unload a script: far longer than the program
/// needs to exit, and shorter than it waits for the reply.
const UNLOAD_DELAY: Duration = Duration::from_millis(500);

#[derive(Default)]
struct Scripts {
    /// The script path and plugin name of each script that has not run.
    waiting: Mutex<Vec<(String, String)>>,
    loaded: Mutex<Vec<String>>,
    unloaded: Mutex<Vec<String>>,
}

struct FakeKwin(Arc<Scripts>);

/// The string that the script assigns to `name`.
fn script_value(script: &str, name: &str) -> String {
    let start = format!("var {name} = ");
    let value = script
        .lines()
        .find_map(|line| line.trim().strip_prefix(&start))
        .unwrap();
    serde_json::from_str(value.trim_end_matches(';')).unwrap()
}

#[zbus::interface(name = "org.kde.kwin.Scripting")]
impl FakeKwin {
    #[zbus(name = "loadScript")]
    fn load_script(&self, path: &str, plugin_name: &str) -> i32 {
        let script = (path.to_string(), plugin_name.to_string());
        self.0.waiting.lock().unwrap().push(script);
        self.0.loaded.lock().unwrap().push(plugin_name.to_string());
        1
    }

    #[zbus(name = "start")]
    async fn start(&self, #[zbus(connection)] connection: &zbus::Connection) {
        let waiting = std::mem::take(&mut *self.0.waiting.lock().unwrap());
        for (path, plugin_name) in waiting {
            let script = fs::read_to_string(path).expect("KWin reads the script file");
            let service = script_value(&script, "serviceName");
            let object_path = script_value(&script, "objectPath");
            let answer = json!({"backend": "kwin", "pluginName": plugin_name, "windows": [{
                "uuid": "{11111111-2222-3333-4444-555555555555}",
                "caption": "fixture window",
                "active": true,
            }]})
            .to_string();
            let connection = connection.clone();
            tokio::spawn(async move {
                let _ = connection
                    .call_method(
                        Some(service.as_str()),
                        object_path.as_str(),
                        Some("dev.avifenesh.ComputerUseLinux.KWinWindowQuery"),
                        "ReceiveWindows",
                        &(answer.as_str()),
                    )
                    .await;
            });
        }
    }

    #[zbus(name = "unloadScript")]
    async fn unload_script(&self, plugin_name: &str) -> bool {
        sleep(UNLOAD_DELAY).await;
        self.0
            .unloaded
            .lock()
            .unwrap()
            .push(plugin_name.to_string());
        true
    }
}

/// A private session bus that serves only the fake KWin, and the directory that
/// is the program's whole home.
struct Desktop {
    scripts: Arc<Scripts>,
    dir: PathBuf,
    address: String,
    bus: Child,
    _service: zbus::Connection,
}

impl Drop for Desktop {
    fn drop(&mut self) {
        let _ = self.bus.kill();
        let _ = self.bus.wait();
        let _ = fs::remove_dir_all(&self.dir);
    }
}

impl Desktop {
    async fn start() -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let dir = std::env::temp_dir().join(format!(
            "cul-kwin-exit-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(dir.join("tmp")).unwrap();
        let mut bus = std::process::Command::new("dbus-daemon")
            .args(["--session", "--nofork", "--nopidfile", "--print-address=1"])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("start private dbus-daemon");
        let mut address = String::new();
        BufReader::new(bus.stdout.take().unwrap())
            .read_line(&mut address)
            .unwrap();
        let address = address.trim().to_string();
        let scripts = Arc::new(Scripts::default());
        let service = zbus::connection::Builder::address(address.as_str())
            .name("org.kde.KWin")
            .serve_at("/Scripting", FakeKwin(Arc::clone(&scripts)))
            .build()
            .await
            .unwrap();
        Self {
            scripts,
            dir,
            address,
            bus,
            _service: service,
        }
    }

    /// The program, with every variable that it looks for a desktop in naming
    /// the private bus or something that does not exist.
    fn program(&self, argument: &str) -> Command {
        let missing = self.dir.join("missing");
        let mut command = Command::new(env!("CARGO_BIN_EXE_computer-use-linux"));
        command
            .arg(argument)
            .kill_on_drop(true)
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .env("HOME", &self.dir)
            .env("XDG_CONFIG_HOME", self.dir.join("config"))
            .env("GIT_CONFIG_GLOBAL", self.dir.join("gitconfig"))
            .env("XDG_RUNTIME_DIR", &self.dir)
            .env("TMPDIR", self.dir.join("tmp"))
            .env("DBUS_SESSION_BUS_ADDRESS", &self.address)
            .env("XDG_SESSION_TYPE", "x11")
            .env("DISPLAY", missing.join("display"))
            .env("XAUTHORITY", missing.join("xauthority"))
            .env("WAYLAND_DISPLAY", missing.join("wayland"))
            .env("YDOTOOL_SOCKET", missing.join("ydotool"))
            .env("XDG_CURRENT_DESKTOP", "none")
            .env("XDG_SESSION_DESKTOP", "none")
            .env("DESKTOP_SESSION", "none")
            .env("HYPRLAND_INSTANCE_SIGNATURE", "none");
        command
    }

    /// Every script that was loaded is unloaded, and no script file is left.
    fn assert_nothing_left(&self) {
        let mut loaded = self.scripts.loaded.lock().unwrap().clone();
        let mut unloaded = self.scripts.unloaded.lock().unwrap().clone();
        loaded.sort();
        unloaded.sort();
        assert!(!loaded.is_empty(), "the program did not query KWin");
        assert_eq!(unloaded, loaded, "the program left a script loaded");
        assert_eq!(fs::read_dir(self.dir.join("tmp")).unwrap().count(), 0);
    }
}

#[tokio::test]
async fn the_windows_command_exits_after_its_unload() {
    let desktop = Desktop::start().await;
    let output = timeout(WAIT, desktop.program("windows").output())
        .await
        .expect("the command did not exit")
        .unwrap();
    desktop.assert_nothing_left();
    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("fixture window"));
}

#[tokio::test]
async fn the_windows_command_unloads_before_it_prints_to_a_closed_stdout() {
    let desktop = Desktop::start().await;
    let mut command = desktop.program("windows");
    let mut child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    // The command cannot have printed yet: the fake KWin answers on this thread,
    // which has not yielded since the spawn.
    drop(child.stdout.take());
    let output = timeout(WAIT, child.wait_with_output())
        .await
        .expect("the command did not exit")
        .unwrap();
    desktop.assert_nothing_left();
    // The print did reach the closed pipe.
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("Broken pipe"), "{stderr}");
}

#[tokio::test]
async fn the_server_exits_after_its_unload() {
    for signal in [None, Some(libc::SIGTERM)] {
        let desktop = Desktop::start().await;
        let mut server = desktop
            .program("mcp")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let mut stdin = server.stdin.take().unwrap();
        let mut lines = tokio::io::BufReader::new(server.stdout.take().unwrap()).lines();
        for message in [
            json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "unload-test", "version": "0"}
            }}),
            json!({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json!({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "list_windows", "arguments": {}}}),
        ] {
            let line = format!("{message}\n");
            stdin.write_all(line.as_bytes()).await.unwrap();
        }
        loop {
            let line = timeout(WAIT, lines.next_line())
                .await
                .expect("list_windows was not answered")
                .unwrap()
                .expect("the server closed stdout");
            if serde_json::from_str::<Value>(&line).unwrap()["id"] == 2 {
                assert!(line.contains("fixture window"), "{line}");
                break;
            }
        }

        // The answer is out, and the fake KWin has yet to unload the script.
        let stdin = match signal {
            Some(signal) => {
                let pid = server.id().unwrap() as i32;
                // SAFETY: signals only the child that this test started.
                assert_eq!(unsafe { libc::kill(pid, signal) }, 0);
                Some(stdin)
            }
            None => {
                drop(stdin);
                None
            }
        };
        let status = timeout(WAIT, server.wait())
            .await
            .expect("the server did not exit")
            .unwrap();
        desktop.assert_nothing_left();
        assert_eq!(status.signal(), signal);
        drop(stdin);
    }
}
