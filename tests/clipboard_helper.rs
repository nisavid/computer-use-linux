//! The process that keeps the old clipboard contents, as the built program runs
//! it, against a fake compositor on a private socket.

// Each user of it needs only a part.
#[allow(dead_code)]
#[path = "../src/data_control/fake_compositor.rs"]
mod fake_compositor;

use computer_use_linux::clipboard_helper::{Contents, Format, Helper, Outcome};
use fake_compositor::{copied, FakeCompositor, Protocols, ONLY_REPLACE_EMPTY};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::atomic::{AtomicU32, Ordering},
    thread::sleep,
    time::{Duration, Instant},
};

const LIMIT: Duration = Duration::from_secs(5);
const PASTE: &str = "application/x-test-paste-1";
const MARK: &str = "x-kde-passwordManagerHint";
/// Announces three bytes of text.
const HEADER: &str = r#"{"replaces":"application/x-test-paste-1","mark":null,"formats":[{"mime_type":"text/plain","bytes":3}]}"#;
const RESTORED: Outcome = Outcome::Restored {
    overwrote_newer_copy: false,
};

/// A desktop whose clipboard holds a paste, and a place for its socket.
struct Desktop {
    compositor: FakeCompositor,
    dir: PathBuf,
}

impl Drop for Desktop {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

impl Desktop {
    fn new(protocols: Protocols) -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("cul-clipboard-{}-{number}", std::process::id());
        let dir = std::env::temp_dir().join(name);
        fs::create_dir(&dir).unwrap();
        let compositor = FakeCompositor::start(protocols);
        compositor.listen(&dir.join("wayland"));
        compositor.copy(copied(&[("text/plain", b"typed"), (PASTE, b"")]));
        Self { compositor, dir }
    }

    fn helper(&self) -> Helper {
        Helper {
            program: env!("CARGO_BIN_EXE_computer-use-linux").into(),
            wayland_socket: self.dir.join("wayland"),
        }
    }

    async fn restore(&self, contents: &Contents) -> Outcome {
        self.helper().start(contents, LIMIT).await.unwrap()
    }

    /// Stop the helper for this desktop as soon as it runs. Then it cannot end by
    /// itself. Its environment names the socket.
    async fn stop_helper(&self) -> i32 {
        let socket = self.dir.join("wayland").display().to_string();
        loop {
            let mut processes = fs::read_dir("/proc").unwrap().flatten();
            let helper = processes.find(|process| {
                let environment = fs::read(process.path().join("environ")).unwrap_or_default();
                String::from_utf8_lossy(&environment).contains(&socket)
            });
            if let Some(helper) = helper {
                let pid = helper.file_name().to_str().unwrap().parse().unwrap();
                signal(pid, libc::SIGSTOP);
                return pid;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    }

    /// Ask for the mark, and let the helper answer too late. `meanwhile` happens
    /// before that.
    fn ask_late(&self, helper: i32, meanwhile: impl FnOnce()) -> fs::File {
        signal(helper, libc::SIGSTOP);
        wait_for("the helper runs on", || is_stopped(helper));
        let mark = self.compositor.request(MARK);
        sleep(Duration::from_millis(800));
        meanwhile();
        signal(helper, libc::SIGCONT);
        mark
    }

    fn start_by_hand(&self) -> Child {
        Command::new(env!("CARGO_BIN_EXE_computer-use-linux"))
            .arg("keep-clipboard")
            .env_clear()
            .env("WAYLAND_DISPLAY", self.dir.join("wayland"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap()
    }

    /// Give the helper this input by hand. Returns its report.
    fn report(&self, input: &[u8]) -> String {
        let mut child = self.start_by_hand();
        // A helper that refuses early does not read all of it.
        let _ = child.stdin.take().unwrap().write_all(input);
        let mut report = String::new();
        let mut stdout = BufReader::new(child.stdout.take().unwrap());
        stdout.read_line(&mut report).unwrap();
        // One that took over stays until something else is copied.
        self.compositor.copy(copied(&[("text/plain", b"next")]));
        assert!(child.wait().unwrap().success());
        report
    }
}

fn contents(formats: &[(&str, &[u8])], mark: Option<usize>) -> Contents {
    let formats = formats.iter().map(|(mime_type, bytes)| Format {
        mime_type: mime_type.to_string(),
        bytes: bytes.to_vec(),
    });
    Contents {
        replaces: PASTE.to_string(),
        formats: formats.collect(),
        mark,
    }
}

fn read_all(mut reader: impl Read) -> Vec<u8> {
    let mut out = Vec::new();
    reader.read_to_end(&mut out).unwrap();
    out
}

/// Whether the process has ended, reaped or not.
fn has_ended(pid: i32) -> bool {
    match fs::read_to_string(format!("/proc/{pid}/stat")) {
        Ok(stat) => stat.rsplit(") ").next().unwrap().starts_with('Z'),
        Err(_) => true,
    }
}

/// Whether every thread has stopped. The signal takes a moment.
fn is_stopped(pid: i32) -> bool {
    let threads = fs::read_dir(format!("/proc/{pid}/task")).unwrap();
    threads.into_iter().all(|thread| {
        let stat = fs::read_to_string(thread.unwrap().path().join("stat")).unwrap();
        stat.rsplit(") ").next().unwrap().starts_with('T')
    })
}

fn wait_for(what: &str, done: impl Fn() -> bool) {
    let deadline = Instant::now() + LIMIT;
    while !done() {
        assert!(Instant::now() < deadline, "{what}");
        sleep(Duration::from_millis(5));
    }
}

fn signal(pid: i32, signal: libc::c_int) {
    // SAFETY: kill takes no pointers, and pid is a helper that this test started.
    assert_eq!(unsafe { libc::kill(pid, signal) }, 0);
}

#[tokio::test]
async fn every_format_is_kept_until_something_else_is_copied() {
    // Larger than a pipe's buffer.
    let image = vec![7u8; 3 << 20];
    let formats: &[(&str, &[u8])] = &[
        ("text/html", b"<b>old</b>"),
        ("text/plain", b"old"),
        ("image/png", &image),
        ("text/empty", b""),
        ("image/bmp", b"\n{\0\n"),
    ];
    let names: Vec<_> = formats.iter().map(|(name, _)| *name).collect();
    for protocols in [Protocols::Ext, Protocols::Wlr] {
        let desktop = Desktop::new(protocols);
        assert_eq!(desktop.restore(&contents(formats, None)).await, RESTORED);
        let compositor = &desktop.compositor;
        assert_eq!(compositor.mime_types(), names);
        for (name, bytes) in formats {
            assert!(read_all(compositor.request(name)) == *bytes, "{name}");
        }

        let helper = compositor.owner();
        // A reader that is not done yet still gets everything.
        let last_reader = compositor.request("image/png");
        compositor.copy(copied(&[("text/plain", b"next")]));
        sleep(Duration::from_millis(200));
        assert!(read_all(last_reader) == image);
        wait_for("the helper stays", || has_ended(helper));
        assert_eq!(compositor.mime_types(), ["text/plain"]);
    }
}

#[tokio::test]
async fn the_helper_shares_nothing_with_the_server() {
    let desktop = Desktop::new(Protocols::Ext);
    desktop
        .restore(&contents(&[("text/plain", b"private")], None))
        .await;
    let helper = desktop.compositor.owner();
    let proc = PathBuf::from(format!("/proc/{helper}"));
    let stat = fs::read_to_string(proc.join("stat")).unwrap();
    // The fields after the name: state, parent, process group, and session.
    let fields: Vec<_> = stat.rsplit(") ").next().unwrap().split(' ').collect();
    assert_eq!(fields[2..4], [helper.to_string(), helper.to_string()]);
    assert_eq!(fs::read_link(proc.join("cwd")).unwrap(), Path::new("/"));
    // An MCP client may wait until nobody has the server's stderr open.
    let stderr = fs::read_link(proc.join("fd/2")).unwrap();
    assert_eq!(stderr, Path::new("/dev/null"));
    // The server's environment can hold secrets.
    let environment = fs::read(proc.join("environ")).unwrap();
    let socket = desktop.dir.join("wayland");
    let expected = format!("WAYLAND_DISPLAY={}\0", socket.display());
    assert_eq!(String::from_utf8(environment).unwrap(), expected);
    // Other users can read the arguments.
    let arguments = fs::read(proc.join("cmdline")).unwrap();
    assert_eq!(arguments, b"computer-use-linux\0keep-clipboard\0");
}

#[tokio::test]
async fn a_copy_before_the_check_stays() {
    for clear in [false, true] {
        let desktop = Desktop::new(Protocols::Ext);
        if clear {
            desktop.compositor.clear();
        } else {
            desktop
                .compositor
                .copy(copied(&[("text/plain", b"typed"), ("text/new", b"new")]));
        }
        let before = desktop.compositor.mime_types();
        let old = contents(&[("text/plain", b"old")], None);
        assert_eq!(desktop.restore(&old).await, Outcome::SomethingElseCopied);
        assert_eq!(desktop.compositor.mime_types(), before);
    }
}

#[tokio::test]
async fn a_copy_that_is_overwritten_is_reported() {
    let desktop = Desktop::new(Protocols::Ext);
    desktop
        .compositor
        .copy_before_next_offer(copied(&[("text/plain", b"new")]));
    let old = contents(&[("text/old", b"old")], None);
    let overwrote = Outcome::Restored {
        overwrote_newer_copy: true,
    };
    assert_eq!(desktop.restore(&old).await, overwrote);
    assert_eq!(desktop.compositor.mime_types(), ["text/old"]);
}

#[tokio::test]
async fn contents_that_the_compositor_refuses_are_an_error() {
    for protocols in [Protocols::Ext, Protocols::Wlr] {
        let desktop = Desktop::new(protocols);
        let paste = desktop.compositor.mime_types();
        let old = contents(&[("text/plain", b"old"), (ONLY_REPLACE_EMPTY, b"1")], None);
        let error = desktop.helper().start(&old, LIMIT).await.unwrap_err();
        assert!(format!("{error:#}").contains("refused"), "{error:#}");
        assert_eq!(desktop.compositor.mime_types(), paste);
    }
}

#[tokio::test]
async fn a_marked_secret_is_offered_again_after_a_late_answer() {
    let desktop = Desktop::new(Protocols::Ext);
    let compositor = &desktop.compositor;
    let old = contents(&[("text/plain", b"old"), (MARK, b"secret")], Some(1));
    assert_eq!(desktop.restore(&old).await, RESTORED);
    let helper = compositor.owner();
    assert_eq!(read_all(compositor.request(MARK)), b"secret");
    assert_eq!(read_all(compositor.request("text/plain")), b"old");

    // The first offer and three more. The last one that is late ends the helper,
    // because it could give out the mark only.
    for late in 1..=4 {
        let copies = compositor.copies();
        let mut text = None;
        let ask_for_text = || text = Some(compositor.request("text/plain"));
        let mark = desktop.ask_late(helper, ask_for_text);
        assert_eq!(read_all(mark), b"secret", "{late}");
        assert_eq!(read_all(text.unwrap()), b"", "{late}");
        if late < 4 {
            wait_for("no new offer", || compositor.copies() > copies);
            assert_eq!(compositor.mime_types(), ["text/plain", MARK]);
            assert_eq!(compositor.owner(), helper);
            assert_eq!(read_all(compositor.request(MARK)), b"secret");
            assert_eq!(read_all(compositor.request("text/plain")), b"old");
        }
    }
    wait_for("the helper stays", || has_ended(helper));
    compositor.wait_for_mime_types(&[]);
    // A clipboard manager can fill an empty clipboard with an older entry.
    assert_eq!(compositor.withdrawals(), 1);
}

/// The protocol cannot prevent this. But the old contents must not stay in the
/// place of the user's copy, nor come back after the user has cleared them.
#[tokio::test]
async fn a_helper_that_overwrites_a_newer_copy_or_a_clear_gives_up_the_clipboard() {
    for (protocols, clear) in [
        (Protocols::Ext, false),
        (Protocols::Ext, true),
        (Protocols::Wlr, false),
        (Protocols::Wlr, true),
    ] {
        let desktop = Desktop::new(protocols);
        let compositor = &desktop.compositor;
        let old = contents(&[("text/plain", b"old"), (MARK, b"secret")], Some(1));
        assert_eq!(desktop.restore(&old).await, RESTORED);
        let helper = compositor.owner();
        let (sender, changes) = std::sync::mpsc::channel();
        compositor.watch(sender);
        let mark = desktop.ask_late(helper, || {
            if clear {
                compositor.clear_before_next_offer();
            } else {
                compositor.copy_before_next_offer(copied(&[("text/new", b"new")]));
            }
        });
        assert_eq!(read_all(mark), b"secret");
        wait_for("the helper stays", || has_ended(helper));
        compositor.wait_for_mime_types(&[]);
        let changes: Vec<_> = changes.try_iter().map(|change| change.mime_types).collect();
        let newer: &[&str] = if clear { &[] } else { &["text/new"] };
        // Now a clipboard manager can put the user's copy back.
        assert_eq!(changes, [newer, &["text/plain", MARK], &[]]);
    }
}

/// The compositor has the new offer already, but has not handled it.
#[tokio::test]
async fn a_change_before_a_slow_compositor_sets_the_next_offer_is_noticed() {
    for clear in [false, true] {
        let desktop = Desktop::new(Protocols::Ext);
        let compositor = &desktop.compositor;
        let old = contents(&[("text/plain", b"old"), (MARK, b"secret")], Some(1));
        assert_eq!(desktop.restore(&old).await, RESTORED);
        let helper = compositor.owner();
        let (sender, changes) = std::sync::mpsc::channel();
        compositor.watch(sender);
        let slow = Duration::from_millis(1500);
        let mark = desktop.ask_late(helper, || compositor.delay_next_offer(slow));
        assert_eq!(read_all(mark), b"secret");
        compositor.wait_for_delayed_offer();
        if clear {
            compositor.clear();
        } else {
            compositor.copy(copied(&[("text/new", b"new")]));
        }
        wait_for("the helper stays", || has_ended(helper));
        compositor.wait_for_mime_types(&[]);
        let changes: Vec<_> = changes.try_iter().map(|change| change.mime_types).collect();
        let newer: &[&str] = if clear { &[] } else { &["text/new"] };
        assert_eq!(changes, [newer, &["text/plain", MARK], &[]]);
    }
}

/// Only a repeated offer gives way to a clear.
#[tokio::test]
async fn the_first_offer_stays_after_a_clear() {
    let desktop = Desktop::new(Protocols::Ext);
    desktop.compositor.clear_before_next_offer();
    let old = contents(&[("text/plain", b"old"), (MARK, b"secret")], Some(1));
    assert_eq!(desktop.restore(&old).await, RESTORED);
    sleep(Duration::from_millis(300));
    assert_eq!(desktop.compositor.mime_types(), ["text/plain", MARK]);
}

/// Longer than any step of the helper may take.
#[tokio::test]
async fn a_slow_compositor_after_a_late_answer_loses_nothing() {
    let slow = Duration::from_millis(2500);
    for frozen in [true, false] {
        let desktop = Desktop::new(Protocols::Ext);
        let compositor = &desktop.compositor;
        let old = contents(&[("text/plain", b"old"), (MARK, b"secret")], Some(1));
        assert_eq!(desktop.restore(&old).await, RESTORED);
        let helper = compositor.owner();
        let copies = compositor.copies();

        // It either answers nothing, or takes long to set the next offer.
        let mark = desktop.ask_late(helper, || {
            if frozen {
                compositor.freeze();
            } else {
                compositor.delay_next_offer(slow);
            }
        });
        assert_eq!(read_all(mark), b"secret");
        sleep(slow);
        compositor.thaw();
        wait_for("no new offer", || compositor.copies() > copies);
        assert_eq!(compositor.owner(), helper);
        assert_eq!(read_all(compositor.request(MARK)), b"secret");
        assert_eq!(read_all(compositor.request("text/plain")), b"old");
        // It stays, and the clipboard was never empty, which a clipboard manager
        // would have filled.
        sleep(Duration::from_millis(500));
        assert_eq!(compositor.owner(), helper);
        assert_eq!(compositor.withdrawals(), 0);

        // Only the newest offer counts, and it still ends with the next copy.
        compositor.copy(copied(&[("text/plain", b"next")]));
        wait_for("the helper stays", || has_ended(helper));
        assert_eq!(compositor.mime_types(), ["text/plain"]);
    }
}

#[tokio::test]
async fn a_helper_that_cannot_offer_again_still_ends_with_its_offer() {
    for desktop_ends in [false, true] {
        let desktop = Desktop::new(Protocols::Ext);
        let compositor = &desktop.compositor;
        let old = contents(&[("text/plain", b"old"), (MARK, b"secret")], Some(1));
        assert_eq!(desktop.restore(&old).await, RESTORED);
        let helper = compositor.owner();
        let mark = desktop.ask_late(helper, || compositor.freeze());
        assert_eq!(read_all(mark), b"secret");
        sleep(Duration::from_millis(2500));
        if desktop_ends {
            drop(desktop);
            wait_for("the helper stays", || has_ended(helper));
        } else {
            compositor.copy(copied(&[("text/new", b"new")]));
            compositor.thaw();
            wait_for("the helper stays", || has_ended(helper));
            assert_eq!(compositor.mime_types(), ["text/new"]);
        }
    }
}

#[tokio::test]
async fn a_helper_that_is_not_ready_in_time_is_killed_and_takes_nothing_over() {
    let limit = Duration::from_millis(1500);
    for caller_stops in [false, true] {
        let desktop = Desktop::new(Protocols::Ext);
        let paste = desktop.compositor.mime_types();
        desktop.compositor.freeze();
        let old = contents(&[("text/old", b"old")], None);
        let helper = desktop.helper();
        let pid = if caller_stops {
            let start = tokio::time::timeout(limit, helper.start(&old, LIMIT));
            let (result, pid) = tokio::join!(start, desktop.stop_helper());
            assert!(result.is_err());
            pid
        } else {
            let (result, pid) = tokio::join!(helper.start(&old, limit), desktop.stop_helper());
            let error = result.unwrap_err();
            assert!(format!("{error:#}").contains("in time"), "{error:#}");
            // It is gone before the caller goes on, not only soon after.
            assert!(!Path::new(&format!("/proc/{pid}")).exists());
            pid
        };
        wait_for("the helper was not killed", || has_ended(pid));
        desktop.compositor.thaw();
        sleep(Duration::from_millis(500));
        assert_eq!(desktop.compositor.mime_types(), paste);
    }
}

#[test]
fn the_contents_are_kept_if_the_server_ends_before_the_report() {
    let desktop = Desktop::new(Protocols::Ext);
    desktop.compositor.freeze();
    let mut child = desktop.start_by_hand();
    drop(child.stdout.take());
    let mut stdin = child.stdin.take().unwrap();
    stdin
        .write_all(format!("{HEADER}\nold").as_bytes())
        .unwrap();
    drop(stdin);
    desktop.compositor.thaw();
    desktop.compositor.wait_for_mime_types(&["text/plain"]);
    let reader = desktop.compositor.request("text/plain");
    assert_eq!(read_all(reader), b"old");
    desktop.compositor.clear();
    assert!(child.wait().unwrap().success());
}

#[tokio::test]
async fn a_helper_that_cannot_start_or_connect_is_an_error() {
    let desktop = Desktop::new(Protocols::Neither);
    let old = contents(&[("text/old", b"old")], None);
    let error = desktop.helper().start(&old, LIMIT).await.unwrap_err();
    let error = format!("{error:#}");
    assert!(error.contains("ext-data-control-v1"), "{error}");

    let missing = Helper {
        program: desktop.dir.join("missing"),
        ..desktop.helper()
    };
    let error = missing.start(&old, LIMIT).await.unwrap_err();
    let error = format!("{error:#}");
    assert!(error.contains("failed to start"), "{error}");
}

/// The input format, and that only complete and valid input changes anything.
#[test]
fn only_complete_input_changes_the_clipboard() {
    let header = HEADER;
    let too_large = header.replace(":3}", ":67108865}");
    let two_large = header.replace(
        "\"bytes\":3}",
        "\"bytes\":67108864},{\"mime_type\":\"text/html\",\"bytes\":18446744073709551615}",
    );
    for (input, error) in [
        (String::new(), "incomplete"),
        (header.to_string(), "incomplete"),
        (format!("{header}\nol"), "incomplete"),
        (format!("{header}\nolder"), "more"),
        (format!("{too_large}\nold"), "too large"),
        (format!("{two_large}\nold"), "too large"),
        ("\n".to_string(), "invalid"),
        (header.replace("null", "1") + "\nold", "mark"),
    ] {
        let desktop = Desktop::new(Protocols::Ext);
        let copies = desktop.compositor.copies();
        let report = desktop.report(input.as_bytes());
        assert!(report.starts_with(r#"{"Err":"#), "{report}");
        assert!(report.contains(error), "{input}: {report}");
        // Only the copy that `report` makes at its end.
        assert_eq!(desktop.compositor.copies(), copies + 1, "{input}");
    }
    let desktop = Desktop::new(Protocols::Ext);
    let report = desktop.report(format!("{header}\nold").as_bytes());
    assert_eq!(
        report,
        "{\"Ok\":{\"restored\":{\"overwrote_newer_copy\":false}}}\n"
    );
}
