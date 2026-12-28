//! The control protocol of `examples/fake_compositor.rs`, with the built
//! clipboard helper as its client.

#[allow(dead_code)]
#[path = "../examples/fake_compositor.rs"]
mod program;

use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::unix::net::UnixStream,
    path::PathBuf,
    process::{Child, Command, Stdio},
    thread::{spawn, JoinHandle},
    time::Duration,
};

const MARK: &str = "x-kde-passwordManagerHint";

struct Program {
    dir: PathBuf,
    input: UnixStream,
    output: BufReader<UnixStream>,
    thread: Option<JoinHandle<()>>,
}

impl Drop for Program {
    fn drop(&mut self) {
        // It ends with its input.
        let _ = self.input.shutdown(std::net::Shutdown::Write);
        let ended = self.thread.take().unwrap().join();
        let _ = fs::remove_dir_all(&self.dir);
        if !std::thread::panicking() {
            ended.unwrap();
        }
    }
}

impl Program {
    fn start(name: &str, protocols: &'static str) -> Self {
        let id = std::process::id();
        let dir = std::env::temp_dir().join(format!("cul-compositor-{name}-{id}"));
        fs::create_dir(&dir).unwrap();
        let (ours, theirs) = UnixStream::pair().unwrap();
        ours.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        let socket = dir.join("wayland");
        let thread = spawn(move || {
            let input = BufReader::new(theirs.try_clone().unwrap());
            assert!(program::run(&socket, protocols, input, theirs));
        });
        let mut program = Self {
            dir,
            input: ours.try_clone().unwrap(),
            output: BufReader::new(ours),
            thread: Some(thread),
        };
        assert_eq!(program.line(), json!({"event": "ready"}));
        program
    }

    fn send(&mut self, order: Value) {
        writeln!(self.input, "{order}").unwrap();
    }

    fn line(&mut self) -> Value {
        let mut line = String::new();
        self.output.read_line(&mut line).unwrap();
        serde_json::from_str(&line).unwrap()
    }

    /// The next lines, whose order is not defined.
    fn lines<const N: usize>(&mut self, expected: [Value; N]) {
        let mut lines: Vec<_> = (0..N).map(|_| self.line()).collect();
        for value in expected {
            let index = lines.iter().position(|line| *line == value);
            lines.remove(index.unwrap_or_else(|| panic!("no {value} in {lines:?}")));
        }
    }

    /// The built helper offers "old" with the mark once the paste is there.
    fn start_helper(&self) -> Child {
        let mut child = Command::new(env!("CARGO_BIN_EXE_computer-use-linux"))
            .arg("keep-clipboard")
            .env_clear()
            .env("WAYLAND_DISPLAY", self.dir.join("wayland"))
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let header = json!({"replaces": "x-paste", "mark": 1, "formats": [
            {"mime_type": "text/plain", "bytes": 3}, {"mime_type": MARK, "bytes": 6},
        ]});
        let mut stdin = child.stdin.take().unwrap();
        write!(stdin, "{header}\noldsecret").unwrap();
        child
    }
}

#[test]
fn the_program_reports_and_reads_what_its_clients_offer() {
    for protocols in ["ext", "wlr"] {
        let mut program = Program::start(protocols, protocols);
        program.send(
            json!({"id": 1, "do": "copy", "formats": [["text/plain", "λ"], ["x-paste", ""]]}),
        );
        program.lines([
            json!({"id": 1, "ok": null}),
            json!({"event": "changed", "formats": ["text/plain", "x-paste"], "by_client": false}),
        ]);
        program.send(json!({"id": 2, "do": "read", "format": "text/plain"}));
        assert_eq!(program.line(), json!({"id": 2, "ok": "λ"}));
        program.send(json!({"id": 3, "do": "read", "format": "text/html"}));
        assert_eq!(program.line(), json!({"id": 3, "ok": null}));

        let mut helper = program.start_helper();
        let kept = json!({"event": "changed", "formats": ["text/plain", MARK], "by_client": true});
        assert_eq!(program.line(), kept);
        program.send(json!({"id": 4, "do": "read", "format": MARK}));
        assert_eq!(program.line(), json!({"id": 4, "ok": "secret"}));
        program.send(json!({"id": 10, "do": "read", "format": "text/html"}));
        assert_eq!(program.line(), json!({"id": 10, "ok": null}));

        // A read that gets no answer holds up nothing else.
        program.send(json!({"id": 5, "do": "freeze"}));
        program.send(json!({"id": 6, "do": "read", "format": "text/plain"}));
        program.send(json!({"id": 7, "do": "formats"}));
        assert_eq!(program.line(), json!({"id": 5, "ok": null}));
        assert_eq!(program.line(), json!({"id": 7, "ok": ["text/plain", MARK]}));
        program.send(json!({"id": 8, "do": "thaw"}));
        program.lines([json!({"id": 8, "ok": null}), json!({"id": 6, "ok": "old"})]);

        program.send(json!({"id": 9, "do": "clear"}));
        program.lines([
            json!({"id": 9, "ok": null}),
            json!({"event": "changed", "formats": [], "by_client": false}),
        ]);
        assert!(helper.wait().unwrap().success());
    }
}

#[test]
fn an_invalid_order_is_answered_with_an_error() {
    let mut program = Program::start("invalid", "ext");
    program.send(json!({"id": 1, "do": "dance"}));
    let reply = program.line();
    assert!(
        reply["error"].as_str().unwrap().contains("dance"),
        "{reply}"
    );
}
