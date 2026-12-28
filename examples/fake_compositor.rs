//! A compositor for tests that are not written in Rust. It has a seat and a
//! clipboard, and nothing else.
//!
//! ```text
//! fake_compositor SOCKET [ext|wlr|both|neither]
//! ```
//!
//! SOCKET is an absolute path for WAYLAND_DISPLAY, and the word chooses the
//! data-control protocols, by default `ext`. The program is controlled by JSON
//! objects, one on each line, and ends with its input.
//!
//! | Input | Reply (`ok`) |
//! |---|---|
//! | `{"id":1,"do":"copy","formats":[["text/plain","old"]]}` | `null` |
//! | `{"id":2,"do":"clear"}` | `null` |
//! | `{"id":3,"do":"formats"}` | the format names on the clipboard |
//! | `{"id":4,"do":"read","format":"text/plain"}` | the text, or `null` if that format is not there |
//! | `{"id":5,"do":"freeze"}`, `{"id":6,"do":"thaw"}` | `null` |
//!
//! `copy` acts as another application, and `read` as one that pastes. A reply is
//! `{"id":1,"ok":null}` or `{"id":1,"error":"..."}`. The reply to a `read` comes
//! when the owner closes the pipe, so other replies can overtake it.
//!
//! The first line of the output is `{"event":"ready"}`. Each change of the
//! clipboard is one line more, also while it is frozen:
//! `{"event":"changed","formats":["text/plain"],"by_client":true}`. `by_client`
//! says that a client of this compositor offers it, and not `copy`.

// This program needs only a part of it.
#[allow(dead_code)]
#[path = "../src/data_control/fake_compositor.rs"]
mod fake_compositor;

use fake_compositor::{Change, FakeCompositor, Protocols};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, Read, Write},
    path::Path,
    sync::{mpsc, Arc, Mutex},
    thread::spawn,
};

#[derive(Deserialize)]
struct Request {
    id: Value,
    #[serde(flatten)]
    order: Order,
}

#[derive(Deserialize)]
#[serde(tag = "do", rename_all = "snake_case")]
enum Order {
    Copy { formats: Vec<(String, String)> },
    Clear,
    Formats,
    Read { format: String },
    Freeze,
    Thaw,
}

/// Replies and events come from several threads.
struct Output<W>(Arc<Mutex<W>>);

impl<W> Clone for Output<W> {
    fn clone(&self) -> Self {
        Self(self.0.clone())
    }
}

impl<W: Write> Output<W> {
    fn line(&self, value: &Value) {
        let mut output = self.0.lock().unwrap();
        // Nobody reads it any more once the test has ended.
        let _ = writeln!(output, "{value}").and_then(|()| output.flush());
    }

    fn reply(&self, id: &Value, result: Result<Value, String>) {
        self.line(&match result {
            Ok(value) => json!({"id": id, "ok": value}),
            Err(error) => json!({"id": id, "error": error}),
        });
    }
}

fn main() {
    let arguments: Vec<_> = std::env::args().skip(1).collect();
    let (socket, protocols) = match arguments.as_slice() {
        [socket] => (socket, "ext"),
        [socket, protocols] => (socket, protocols.as_str()),
        _ => usage(),
    };
    let input = io::stdin().lock();
    if !run(Path::new(socket), protocols, input, io::stdout()) {
        usage();
    }
}

fn usage() -> ! {
    eprintln!("usage: fake_compositor SOCKET [ext|wlr|both|neither]");
    std::process::exit(2);
}

/// Serve clients at `socket` until `input` ends. Returns false at once if there
/// is no such choice of protocols.
pub fn run(
    socket: &Path,
    protocols: &str,
    input: impl BufRead,
    output: impl Write + Send + 'static,
) -> bool {
    let protocols = match protocols {
        "ext" => Protocols::Ext,
        "wlr" => Protocols::Wlr,
        "both" => Protocols::Both,
        "neither" => Protocols::Neither,
        _ => return false,
    };
    let output = Output(Arc::new(Mutex::new(output)));
    let compositor = FakeCompositor::start(protocols);
    let (watcher, changes) = mpsc::channel();
    compositor.watch(watcher);
    compositor.listen(socket);
    output.line(&json!({"event": "ready"}));
    spawn({
        let output = output.clone();
        move || {
            for Change {
                mime_types,
                by_client,
            } in changes
            {
                output.line(
                    &json!({"event": "changed", "formats": mime_types, "by_client": by_client}),
                );
            }
        }
    });
    for line in input.lines() {
        let Ok(line) = line else { break };
        match serde_json::from_str::<Request>(&line) {
            Ok(Request { id, order }) => obey(&compositor, &output, id, order),
            Err(error) => output.reply(&Value::Null, Err(error.to_string())),
        }
    }
    true
}

fn obey<W: Write + Send + 'static>(
    compositor: &FakeCompositor,
    output: &Output<W>,
    id: Value,
    order: Order,
) {
    let reply = match order {
        Order::Copy { formats } => {
            let formats = formats.into_iter();
            compositor.copy(formats.map(|(name, text)| (name, text.into())).collect());
            Value::Null
        }
        Order::Clear => {
            compositor.clear();
            Value::Null
        }
        Order::Formats => json!(compositor.mime_types()),
        Order::Read { format } => {
            if let Some(reader) = compositor.request_if_offered(&format) {
                // A client can hold a format back for as long as it likes.
                let output = output.clone();
                spawn(move || output.reply(&id, read_text(reader).map(Value::from)));
                return;
            }
            match compositor.copied_bytes(&format) {
                Some(bytes) => Value::from(String::from_utf8(bytes).expect("copied as text")),
                None => Value::Null,
            }
        }
        Order::Freeze => {
            compositor.freeze();
            Value::Null
        }
        Order::Thaw => {
            compositor.thaw();
            Value::Null
        }
    };
    output.reply(&id, Ok(reply));
}

fn read_text(mut reader: impl Read) -> Result<String, String> {
    let mut text = String::new();
    match reader.read_to_string(&mut text) {
        Ok(_) => Ok(text),
        Err(error) => Err(error.to_string()),
    }
}
