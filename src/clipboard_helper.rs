//! A process that keeps the clipboard's old contents after a paste.
//!
//! The compositor does not store the clipboard: whoever offers the contents has
//! to stay and answer requests for them. The server can end at any time, so it
//! starts this process from its own program and hands it the contents over a
//! pipe. The process checks that the clipboard still holds the paste, replaces
//! it, reports, and then stays until something else is copied. If the contents
//! have a mark, it can also give them up earlier: see `Contents::mark`. It never
//! gets the text that was pasted.

use crate::data_control::{
    wayland_socket, Access, ActiveOffer, Clipboard, Guard, OfferStatus, Replaced,
};
use anyhow::{anyhow, bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    io::{self, BufRead, Read, Write},
    path::PathBuf,
    process::Stdio,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, Command},
};

pub use crate::data_control::Format;

/// The argument that makes the server's program run this instead. It is not for
/// users, so the help does not list it.
pub(crate) const COMMAND: &str = "keep-clipboard";

/// The most that one process keeps, so the most that the server may save.
pub(crate) const MAX_BYTES: usize = 64 << 20;
const MAX_HEADER_BYTES: u64 = 1 << 20;
const MAX_REPORT_BYTES: u64 = 64 << 10;

/// How long the process may take for each step that needs the compositor.
const STEP_LIMIT: Duration = Duration::from_secs(2);

/// Klipper gives up on the mark after a second. An answer that can have taken
/// longer than this counts as too late, for the paste as for the old contents.
pub(crate) const MARK_LIMIT: Duration = Duration::from_millis(500);

/// How often the contents are offered again after a late answer to a request for
/// the mark.
const REPEATS: u32 = 3;

/// The pause after a failed attempt to offer the contents again.
const RETRY_AFTER: Duration = Duration::from_secs(1);

/// How long a killed process may take to end.
const REAP_LIMIT: Duration = Duration::from_secs(1);

/// What to put back on the clipboard.
#[derive(Debug)]
pub struct Contents {
    /// A format name that only the server's own offer has. It shows that the
    /// clipboard still holds the paste.
    pub replaces: String,
    pub formats: Vec<Format>,
    /// The position of the format that tells clipboard managers not to store the
    /// others, if there is one.
    ///
    /// Setting this also turns on the guard against late answers: once a request
    /// for this format was answered late, or the answer was not taken, nobody gets
    /// the other formats from that offer any more. The contents are then offered
    /// again. The process ends, and they are gone, after the fourth time, or if the
    /// new offer has overwritten a newer copy or a clear. So an offer that has to
    /// stay, such as an empty one, has `None` here even though that format is among
    /// its formats.
    pub mark: Option<usize>,
}

/// The first line of the input. The contents of the formats follow, one after the
/// other.
#[derive(Serialize, Deserialize)]
struct Header {
    replaces: String,
    mark: Option<usize>,
    formats: Vec<FormatHeader>,
}

#[derive(Serialize, Deserialize)]
struct FormatHeader {
    mime_type: String,
    bytes: usize,
}

/// What became of the contents.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    /// They are on the clipboard, and stay after the server ends. With a mark, they
    /// can still be given up later, which nobody is told: see [`Contents::mark`].
    Restored {
        /// Something was copied between the check and the replacement, and is
        /// lost. This says nothing about later offers.
        overwrote_newer_copy: bool,
    },
    /// The clipboard no longer held the paste, so nothing changed.
    SomethingElseCopied,
}

/// The only line of the output.
type Report = Result<Outcome, String>;

/// How to start the process.
#[derive(Debug, Clone)]
pub struct Helper {
    pub program: PathBuf,
    pub wayland_socket: PathBuf,
}

impl Helper {
    /// This program, even if its file has been replaced, and the desktop in the
    /// environment.
    pub fn from_env() -> Result<Self> {
        Ok(Self {
            program: "/proc/self/exe".into(),
            wayland_socket: wayland_socket()?,
        })
    }

    /// Put `contents` back on the clipboard. After an error, or if the caller
    /// stops waiting, the process is killed. So it does not hold the clipboard
    /// and will not take it, though it may already have replaced the paste.
    pub async fn start(&self, contents: &Contents, limit: Duration) -> Result<Outcome> {
        let mut unfinished = Unfinished(Some(self.spawn()?));
        let child = unfinished.0.as_mut().expect("it was just started");
        let report = tokio::time::timeout(limit, exchange(child, contents))
            .await
            .context("the clipboard helper did not take over in time")
            .and_then(|report| report?.map_err(|error| anyhow!(error)));
        if report.is_ok() {
            // From now on it is on its own. Tokio reaps it if it ends first.
            unfinished.0 = None;
        } else {
            let _ = child.start_kill();
            let _ = tokio::time::timeout(REAP_LIMIT, child.wait()).await;
        }
        report
    }

    fn spawn(&self) -> Result<Child> {
        let mut command = Command::new(&self.program);
        command
            .arg0(env!("CARGO_PKG_NAME"))
            .arg(COMMAND)
            .env_clear()
            .env("WAYLAND_DISPLAY", &self.wayland_socket)
            .current_dir("/")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            // The process outlives the server, and whoever reads the server's
            // stderr may wait for its end.
            .stderr(Stdio::null());
        // SAFETY: setsid is async-signal-safe, and nothing else runs here.
        unsafe {
            // Whoever stops the server's process group must not stop this too.
            command.pre_exec(|| match libc::setsid() {
                -1 => Err(io::Error::last_os_error()),
                _ => Ok(()),
            });
        }
        command
            .spawn()
            .context("failed to start the clipboard helper")
    }
}

/// A process that has not reported success.
struct Unfinished(Option<Child>);

impl Drop for Unfinished {
    fn drop(&mut self) {
        if let Some(child) = &mut self.0 {
            let _ = child.start_kill();
        }
    }
}

async fn exchange(child: &mut Child, contents: &Contents) -> Result<Report> {
    let stdin = child.stdin.take().context("the helper has no input")?;
    let stdout = child.stdout.take().context("the helper has no output")?;
    // If this fails because the process refused early, its report says why.
    let sent = send(stdin, contents).await;
    let mut report = String::new();
    BufReader::new(stdout.take(MAX_REPORT_BYTES))
        .read_line(&mut report)
        .await
        .context("failed to read the clipboard helper's report")?;
    if report.is_empty() {
        sent.context("failed to send the old contents to the clipboard helper")?;
        bail!("the clipboard helper ended without a report");
    }
    serde_json::from_str(&report).context("the clipboard helper sent an invalid report")
}

/// Closes the input at the end, which tells the process that it is complete.
async fn send(mut stdin: impl AsyncWriteExt + Unpin, contents: &Contents) -> Result<()> {
    let formats = contents.formats.iter().map(|format| FormatHeader {
        mime_type: format.mime_type.clone(),
        bytes: format.bytes.len(),
    });
    let mut header = serde_json::to_vec(&Header {
        replaces: contents.replaces.clone(),
        mark: contents.mark,
        formats: formats.collect(),
    })?;
    header.push(b'\n');
    stdin.write_all(&header).await?;
    for format in &contents.formats {
        stdin.write_all(&format.bytes).await?;
    }
    Ok(())
}

/// Run as the helper process.
pub(crate) async fn run() -> Result<()> {
    let contents = receive(io::stdin().lock());
    let taken = match contents {
        Ok(contents) => take_over(contents).await,
        Err(error) => Err(error),
    };
    let (report, keeper) = match taken {
        Ok(Some((outcome, keeper))) => (Ok(outcome), Some(keeper)),
        Ok(None) => (Ok(Outcome::SomethingElseCopied), None),
        Err(error) => (Err(format!("{error:#}")), None),
    };
    let mut line = serde_json::to_vec::<Report>(&report)?;
    line.push(b'\n');
    // The server may be gone already. The contents are still worth keeping.
    let _ = io::stdout().write_all(&line);
    match keeper {
        Some(keeper) => keeper.keep().await,
        None => Ok(()),
    }
}

/// Read what [`send`] wrote. If the server ended while it wrote, this fails.
fn receive(mut input: impl BufRead) -> Result<Contents> {
    let mut line = Vec::new();
    (&mut input)
        .take(MAX_HEADER_BYTES)
        .read_until(b'\n', &mut line)?;
    ensure!(line.last() == Some(&b'\n'), "the header is incomplete");
    let header: Header = serde_json::from_slice(&line).context("the header is invalid")?;
    let mut sizes = header.formats.iter().map(|format| format.bytes);
    let total = sizes.try_fold(0usize, |total, bytes| total.checked_add(bytes));
    ensure!(
        total.is_some_and(|total| total <= MAX_BYTES),
        "the contents are too large"
    );
    let mut formats = Vec::with_capacity(header.formats.len());
    for FormatHeader { mime_type, bytes } in header.formats {
        let mut contents = vec![0; bytes];
        input
            .read_exact(&mut contents)
            .context("the contents are incomplete")?;
        formats.push(Format {
            mime_type,
            bytes: contents,
        });
    }
    ensure!(
        input.fill_buf()?.is_empty(),
        "more followed than the header announced"
    );
    Ok(Contents {
        replaces: header.replaces,
        formats,
        mark: header.mark,
    })
}

/// Replace the paste. Returns nothing if the clipboard does not hold it.
async fn take_over(contents: Contents) -> Result<Option<(Outcome, Keeper)>> {
    let formats: Arc<[Format]> = contents.formats.into();
    let guard = contents.mark.map(|mark| Guard {
        mark,
        limit: MARK_LIMIT,
        hold: false,
    });
    let deadline = Instant::now() + STEP_LIMIT;
    let mut clipboard = Clipboard::connect(deadline)?;
    if !clipboard.mime_types(deadline)?.contains(&contents.replaces) {
        return Ok(None);
    }
    let mut offer = clipboard.offer(formats.clone(), guard)?;
    let outcome = Outcome::Restored {
        overwrote_newer_copy: offer.wait_until_set(STEP_LIMIT).await? == Replaced::NewerCopy,
    };
    let keeper = Keeper {
        offer,
        formats,
        guard,
    };
    Ok(Some((outcome, keeper)))
}

/// Answers for the contents on the clipboard.
struct Keeper {
    offer: ActiveOffer,
    formats: Arc<[Format]>,
    guard: Option<Guard>,
}

impl Keeper {
    /// Stay until something else is copied or the compositor is gone.
    ///
    /// After a late answer to a request for the mark, an offer gives out nothing
    /// but the mark. The same contents in a new offer make clipboard managers ask
    /// again. If that is late too often, this ends. The contents are then lost,
    /// and Klipper may put its newest entry on the clipboard.
    ///
    /// This also ends if a new offer has overwritten a newer copy, which may be
    /// Klipper's newest entry, or if it has undone a clear, which a password
    /// manager does on purpose.
    async fn keep(mut self) -> Result<()> {
        for repeats_left in (0..=REPEATS).rev() {
            let refused = |status: &OfferStatus| status.access == Access::Refused;
            let status = self.offer.wait_until(Duration::MAX, refused).await?;
            if status.end.is_some() {
                self.offer.finished().await;
                return Ok(());
            }
            if repeats_left == 0 {
                break;
            }
            loop {
                match self.offer_again().await {
                    Ok(false) => break,
                    Ok(true) => bail!("a newer copy or a clear was overwritten"),
                    // The old offer still keeps the clipboard from being empty.
                    Err(_) => {
                        let ended = self.offer.wait_until(RETRY_AFTER, |_| false);
                        if ended.await.is_ok() {
                            break;
                        }
                    }
                }
            }
        }
        bail!("every offer had to be refused");
    }

    /// Replace the offer with a new one, unless something else already did. After
    /// an error, the old one is as it was.
    ///
    /// The protocol can only set the clipboard unconditionally. So this overwrites
    /// a copy or a clear that comes after the check but before the compositor
    /// handles the new offer. Returns whether that happened. False means that the
    /// new offer replaced the old one, or that there is none because something else
    /// had replaced the old one before the check. The only report has been sent, so
    /// nobody else learns of it.
    async fn offer_again(&mut self) -> Result<bool> {
        let clipboard = Clipboard::connect(Instant::now() + STEP_LIMIT)?;
        if !self.offer.check_current(STEP_LIMIT).await? {
            return Ok(false);
        }
        let mut next = clipboard.offer(self.formats.clone(), self.guard)?;
        // From now on the compositor can set it at any time, however slow it is. To
        // withdraw it, or the old one before that, would empty the clipboard. So
        // this waits for as long as it takes.
        let replaced = next.wait_until_set(Duration::MAX).await?;
        self.offer = next;
        // The old offer was there at the check.
        Ok(replaced != Replaced::Known)
    }
}
