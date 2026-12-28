//! The clipboard, through the compositor's data-control protocol:
//! `ext-data-control-v1`, or `wlr-data-control-unstable-v1` where only that is
//! offered. Data-control clients need no window and no focus.
//!
//! This module knows formats and bytes, not what they mean: a mark for a
//! particular clipboard manager is one more [`Format`] that the caller adds. It
//! leaves the primary selection (middle-click paste) alone.

mod io;
mod protocol;

#[cfg(test)]
mod fake_compositor;
#[cfg(test)]
mod tests;

use anyhow::{bail, ensure, Context, Result};
use protocol::{Device, Manager, Offer};
use std::{
    collections::HashMap,
    fmt,
    fs::File,
    io::{pipe, ErrorKind, Read, Write},
    os::fd::{AsFd, OwnedFd},
    os::unix::net::UnixStream,
    time::{Duration, Instant},
};
use tokio::sync::watch;
use wayland_client::{
    backend::{ObjectId, WaylandError},
    protocol::wl_seat::WlSeat,
    Connection, EventQueue, Proxy,
};

const MAX_FORMATS: usize = 64;
const MAX_MIME_TYPE_BYTES: usize = 1024;

/// A reader that takes nothing for this long has given up.
#[cfg(not(test))]
const STALLED_READER: Duration = Duration::from_secs(10);
#[cfg(test)]
const STALLED_READER: Duration = Duration::from_millis(500);

/// Readers that are not done this long after the offer ended are cut off.
#[cfg(not(test))]
const LAST_READERS: Duration = Duration::from_secs(10);
#[cfg(test)]
const LAST_READERS: Duration = Duration::from_secs(2);

/// One format of the clipboard's contents.
#[derive(Clone, PartialEq, Eq)]
pub(crate) struct Format {
    pub(crate) mime_type: String,
    pub(crate) bytes: Vec<u8>,
}

/// Without the contents, which can be private.
impl fmt::Debug for Format {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} ({} bytes)", self.mime_type, self.bytes.len())
    }
}

/// A connection to the compositor's clipboard. Its methods block, each no longer
/// than its deadline.
pub(crate) struct Clipboard {
    connection: Connection,
    queue: EventQueue<State>,
    state: State,
    manager: Manager,
    device: Device,
}

/// What the compositor has said so far.
#[derive(Default)]
struct State {
    globals: Vec<(u32, String)>,
    /// The formats of offers that are not yet known to be the clipboard's.
    introduced: HashMap<ObjectId, MimeTypes>,
    selection: Option<(Offer, MimeTypes)>,
    /// How often the clipboard has changed, counting the first report.
    selections: u64,
    /// The device is no longer usable.
    finished: bool,
    /// Another client's selection replaced this one's.
    cancelled: bool,
    /// Requests for the data of this client's selection.
    requests: Vec<(String, OwnedFd)>,
    roundtrips_started: u64,
    roundtrips_done: u64,
}

/// The names of an offer's formats, each once.
#[derive(Default)]
struct MimeTypes {
    names: Vec<String>,
    /// There were more than [`MAX_FORMATS`]. The rest are not kept.
    too_many: bool,
}

impl State {
    fn global(&self, wanted: &str) -> Option<u32> {
        let mut globals = self.globals.iter();
        globals.find_map(|(name, interface)| (interface == wanted).then_some(*name))
    }

    fn introduce(&mut self, offer: ObjectId) {
        self.introduced.insert(offer, MimeTypes::default());
    }

    fn add_mime_type(&mut self, offer: &ObjectId, mime_type: String) {
        let Some(mime_types) = self.introduced.get_mut(offer) else {
            return;
        };
        if mime_types.names.contains(&mime_type) {
            return;
        }
        if mime_types.names.len() < MAX_FORMATS {
            mime_types.names.push(mime_type);
        } else {
            mime_types.too_many = true;
        }
    }

    fn select(&mut self, offer: Option<Offer>) {
        let selection = offer.map(|offer| {
            let mime_types = self.introduced.remove(&offer.id()).unwrap_or_default();
            (offer, mime_types)
        });
        if let Some((old, _)) = std::mem::replace(&mut self.selection, selection) {
            old.destroy();
        }
        self.selections += 1;
    }

    /// Drop an offer that is not the clipboard's.
    fn discard(&mut self, offer: Option<Offer>) {
        if let Some(offer) = offer {
            self.introduced.remove(&offer.id());
            offer.destroy();
        }
    }
}

impl Clipboard {
    /// Connect to the compositor that the environment names.
    pub(crate) fn connect(deadline: Instant) -> Result<Self> {
        Self::open(io::connect(deadline)?, deadline)
    }

    fn open(stream: UnixStream, deadline: Instant) -> Result<Self> {
        let connection =
            Connection::from_socket(stream).context("failed to start the Wayland connection")?;
        let mut queue = connection.new_event_queue::<State>();
        let mut state = State::default();
        let qh = queue.handle();
        let registry = connection.display().get_registry(&qh, ());
        roundtrip(&connection, &mut queue, &mut state, deadline)?;
        let manager = Manager::bind(&registry, &state, &qh).context(
            "the compositor offers neither ext-data-control-v1 nor wlr-data-control-unstable-v1",
        )?;
        let seat = state
            .global(WlSeat::interface().name)
            .context("the compositor has no seat")?;
        let device = manager.device(&registry.bind(seat, 1, &qh, ()), &qh);
        // The compositor reports the clipboard as soon as the device exists.
        roundtrip(&connection, &mut queue, &mut state, deadline)?;
        ensure!(
            state.selections > 0 && !state.finished,
            "the compositor did not report the clipboard"
        );
        Ok(Self {
            connection,
            queue,
            state,
            manager,
            device,
        })
    }

    /// The clipboard's contents in every offered format, in the offered order.
    /// An empty clipboard has none. If the clipboard changes meanwhile, this
    /// reads the new contents instead.
    pub(crate) fn read(&mut self, max_bytes: usize, deadline: Instant) -> Result<Vec<Format>> {
        loop {
            self.roundtrip(deadline)?;
            let selections = self.state.selections;
            let formats = self.read_selection(max_bytes, deadline);
            if formats.is_err() && Instant::now() >= deadline {
                return formats;
            }
            // An owner that is replaced can stop halfway, which looks like the end.
            self.roundtrip(deadline)?;
            if self.state.selections == selections {
                return formats;
            }
        }
    }

    fn read_selection(&self, max_bytes: usize, deadline: Instant) -> Result<Vec<Format>> {
        let Some((offer, mime_types)) = &self.state.selection else {
            return Ok(Vec::new());
        };
        ensure!(
            !mime_types.too_many,
            "the clipboard offers more than {MAX_FORMATS} formats"
        );
        let mut left = max_bytes;
        let mut formats = Vec::with_capacity(mime_types.names.len());
        for mime_type in &mime_types.names {
            let (reader, writer) = pipe().context("failed to create a pipe")?;
            offer.receive(mime_type, writer.as_fd());
            flush(&self.queue)?;
            drop(writer);
            let bytes = io::read_to_end(reader.into(), left, deadline)
                .with_context(|| format!("failed to read the clipboard as {mime_type}"))?;
            left -= bytes.len();
            formats.push(Format {
                mime_type: mime_type.clone(),
                bytes,
            });
        }
        Ok(formats)
    }

    fn roundtrip(&mut self, deadline: Instant) -> Result<()> {
        roundtrip(&self.connection, &mut self.queue, &mut self.state, deadline)?;
        ensure!(!self.state.finished, SEAT_GONE);
        Ok(())
    }

    /// Put `formats` on the clipboard, replacing what is there. A thread of its
    /// own answers requests for them, so a busy or blocked caller delays no
    /// reader. This returns before the compositor has the offer: use
    /// [`ActiveOffer::check_current`] to wait for that.
    pub(crate) fn offer(self, formats: Vec<Format>) -> Result<ActiveOffer> {
        ensure!(
            (1..=MAX_FORMATS).contains(&formats.len()),
            "cannot offer {} formats",
            formats.len()
        );
        for Format { mime_type, .. } in &formats {
            ensure!(
                (1..=MAX_MIME_TYPE_BYTES).contains(&mime_type.len()) && !mime_type.contains('\0'),
                "cannot offer an unusable MIME type"
            );
        }
        let (control, thread_control) =
            UnixStream::pair().context("failed to create the offer's control socket")?;
        control.set_nonblocking(true)?;
        thread_control.set_nonblocking(true)?;
        let (sender, status) = watch::channel(OfferStatus {
            formats: vec![FormatUse::default(); formats.len()],
            end: None,
            checks_answered: 0,
        });
        let offered_at = Instant::now();
        std::thread::Builder::new()
            .name("clipboard-offer".to_string())
            .spawn(move || {
                // Declared first, so dropped last: a failed write to it means
                // that the end of the offer has been published.
                let mut control = thread_control;
                let publisher = Publisher(sender);
                if let Err(error) = serve(self, &formats, &mut control, &publisher) {
                    publisher.end(OfferEnd::Lost(format!("{error:#}")));
                }
            })
            .context("failed to start the clipboard thread")?;
        Ok(ActiveOffer {
            status,
            control,
            checks_sent: 0,
            offered_at,
        })
    }
}

const SEAT_GONE: &str = "the compositor withdrew the clipboard device";

/// Send what is queued. Returns whether some of it still waits for room.
fn flush(queue: &EventQueue<State>) -> Result<bool> {
    match queue.flush() {
        Ok(()) => Ok(false),
        Err(WaylandError::Io(error)) if io::should_retry(&error) => Ok(true),
        Err(error) => Err(error).context("failed to write to the compositor"),
    }
}

/// Send what is queued, then wait for the compositor or one of `others`. It can
/// return early, without a reason. Then it reads the connection until nothing is
/// left, and returns a time just before that read, if it did read.
fn wait(
    queue: &EventQueue<State>,
    others: &mut [libc::pollfd],
    deadline: Option<Instant>,
) -> Result<Option<Instant>> {
    let blocked = flush(queue)?;
    // Without a guard, events are already waiting to be dispatched.
    let Some(guard) = queue.prepare_read() else {
        return Ok(None);
    };
    let events = if blocked {
        libc::POLLIN | libc::POLLOUT
    } else {
        libc::POLLIN
    };
    let mut fds = vec![io::poll_fd(&guard.connection_fd(), events)];
    fds.extend_from_slice(others);
    io::poll(&mut fds, deadline).context("failed to wait for the compositor")?;
    others.copy_from_slice(&fds[1..]);
    let read_at = Instant::now();
    match guard.read() {
        Ok(_) => {}
        Err(WaylandError::Io(error)) if io::should_retry(&error) => {}
        Err(error) => return Err(error).context("lost the compositor"),
    }
    Ok(Some(read_at))
}

/// Ask the compositor for an answer, which comes after every earlier event.
fn start_roundtrip(connection: &Connection, queue: &EventQueue<State>, state: &mut State) -> u64 {
    state.roundtrips_started += 1;
    let number = state.roundtrips_started;
    connection.display().sync(&queue.handle(), number);
    number
}

fn roundtrip(
    connection: &Connection,
    queue: &mut EventQueue<State>,
    state: &mut State,
    deadline: Instant,
) -> Result<()> {
    let number = start_roundtrip(connection, queue, state);
    loop {
        dispatch(queue, state)?;
        if state.roundtrips_done >= number {
            return Ok(());
        }
        if Instant::now() >= deadline {
            bail!("the compositor did not answer in time");
        }
        wait(queue, &mut [], Some(deadline))?;
    }
}

fn dispatch(queue: &mut EventQueue<State>, state: &mut State) -> Result<()> {
    queue
        .dispatch_pending(state)
        .context("failed to handle the compositor's events")?;
    Ok(())
}

/// Data on its way to one reader.
struct Transfer {
    file: File,
    format: usize,
    asked_after: Instant,
    seen: Instant,
    sent: usize,
    last_progress: Instant,
}

impl Transfer {
    /// Write what fits. Returns whether everything is sent, or an error if the
    /// reader left or stalled.
    fn advance(&mut self, bytes: &[u8]) -> std::io::Result<bool> {
        if self.sent < bytes.len() {
            match self.file.write(&bytes[self.sent..]) {
                Ok(0) => return Err(ErrorKind::WriteZero.into()),
                Ok(count) => {
                    self.sent += count;
                    self.last_progress = Instant::now();
                }
                Err(error) if io::should_retry(&error) => {
                    if Instant::now() >= self.give_up_at() {
                        return Err(ErrorKind::TimedOut.into());
                    }
                }
                Err(error) => return Err(error),
            }
        }
        let done = self.sent == bytes.len();
        // Writing nothing does not show that the reader left.
        if done && io::reader_is_gone(&self.file)? {
            return Err(ErrorKind::BrokenPipe.into());
        }
        Ok(done)
    }

    fn give_up_at(&self) -> Instant {
        self.last_progress + STALLED_READER
    }
}

/// Offer `formats` and answer requests for them until another client's selection
/// replaces them or the handle is dropped, and the last reader is done or has
/// had [`LAST_READERS`] to finish.
fn serve(
    clipboard: Clipboard,
    formats: &[Format],
    control: &mut UnixStream,
    publisher: &Publisher,
) -> Result<()> {
    let Clipboard {
        connection,
        mut queue,
        mut state,
        manager,
        device,
    } = clipboard;
    let names = formats.iter().map(|format| format.mime_type.as_str());
    let source = manager.source(names, &queue.handle());
    device.set_selection(&source);

    // Checks are numbered from 1, after the roundtrips that came before.
    let earlier_roundtrips = state.roundtrips_started;
    let mut uses = vec![FormatUse::default(); formats.len()];
    let mut transfers: Vec<Transfer> = Vec::new();
    let mut withdrawn = false;
    let mut cut_off_at = None;
    // Nobody can have asked before the compositor has the offer.
    let mut previous_read = Instant::now();
    let mut last_read = previous_read;
    loop {
        dispatch(&mut queue, &mut state)?;
        let now = Instant::now();
        for (mime_type, fd) in state.requests.drain(..) {
            // Without a format, dropping fd tells the reader that there is nothing.
            let Some(format) = formats.iter().position(|f| f.mime_type == mime_type) else {
                continue;
            };
            uses[format].requested += 1;
            uses[format].first_requested.get_or_insert(now);
            match io::nonblocking(fd) {
                Ok(file) => transfers.push(Transfer {
                    file,
                    format,
                    asked_after: previous_read,
                    seen: now,
                    sent: 0,
                    last_progress: now,
                }),
                Err(_) => uses[format].failed += 1,
            }
        }
        // Removing a transfer closes its pipe, which tells the reader that this
        // was all.
        let mut finished = Vec::new();
        transfers.retain_mut(|transfer| {
            let cut_off = cut_off_at.is_some_and(|at| now >= at);
            let delivered = match transfer.advance(&formats[transfer.format].bytes) {
                Ok(false) if !cut_off => return true,
                Ok(done) => done,
                Err(_) => false,
            };
            finished.push((
                transfer.format,
                transfer.asked_after,
                transfer.seen,
                delivered,
            ));
            false
        });
        for (format, asked_after, seen, delivered) in finished {
            uses[format].end_transfer(asked_after, seen, delivered);
        }
        publisher.publish(OfferStatus {
            formats: uses.clone(),
            end: state.cancelled.then_some(OfferEnd::Replaced),
            checks_answered: state.roundtrips_done.saturating_sub(earlier_roundtrips),
        });
        if (state.cancelled || withdrawn) && transfers.is_empty() {
            return Ok(());
        }
        ensure!(state.cancelled || !state.finished, SEAT_GONE);
        if state.cancelled || withdrawn {
            cut_off_at.get_or_insert(now + LAST_READERS);
        }

        let mut fds = vec![io::poll_fd(control, libc::POLLIN)];
        if withdrawn {
            // Its hang-up would end every wait at once. poll skips a negative fd.
            fds[0].fd = -1;
        }
        let writable = |transfer: &Transfer| io::poll_fd(&transfer.file, libc::POLLOUT);
        fds.extend(transfers.iter().map(writable));
        let deadlines = transfers.iter().map(Transfer::give_up_at);
        let deadline = deadlines.chain(cut_off_at).min();
        if let Some(read_at) = wait(&queue, &mut fds, deadline)? {
            previous_read = std::mem::replace(&mut last_read, read_at);
        }

        if fds[0].revents != 0 {
            let mut checks = [0; 16];
            match control.read(&mut checks) {
                Ok(0) => {
                    withdrawn = true;
                    source.destroy();
                }
                Ok(count) => (0..count).for_each(|_| {
                    start_roundtrip(&connection, &queue, &mut state);
                }),
                Err(error) if io::should_retry(&error) => {}
                Err(error) => return Err(error).context("lost the offer's control socket"),
            }
        }
    }
}

/// Tells the handle how the offer fares, and that it ended however the thread
/// stops.
struct Publisher(watch::Sender<OfferStatus>);

impl Publisher {
    fn publish(&self, status: OfferStatus) {
        self.0.send_if_modified(|current| {
            let changed = *current != status;
            *current = status;
            changed
        });
    }

    fn end(&self, end: OfferEnd) {
        self.0.send_if_modified(|current| {
            let first = current.end.is_none();
            current.end.get_or_insert(end);
            first
        });
    }
}

impl Drop for Publisher {
    fn drop(&mut self) {
        self.end(OfferEnd::Lost("the clipboard thread stopped".to_string()));
    }
}

/// How often clients have asked for one format, and what came of it.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct FormatUse {
    pub(crate) requested: u32,
    /// All of it was written to the reader's pipe, and the pipe was closed. The
    /// protocol does not say whether the reader has taken it out yet.
    pub(crate) delivered: u32,
    /// The reader left, stalled, or was cut off.
    pub(crate) failed: u32,
    /// When the thread first saw a request. The client can have asked earlier: see
    /// [`Answer::asked_after`].
    pub(crate) first_requested: Option<Instant>,
    pub(crate) last_delivered: Option<Instant>,
    /// Of all answers so far, the one that may have kept its reader waiting
    /// longest.
    pub(crate) slowest_answer: Option<Answer>,
}

impl FormatUse {
    fn end_transfer(&mut self, asked_after: Instant, seen: Instant, delivered: bool) {
        let answer = Answer {
            asked_after,
            seen,
            ended: Instant::now(),
        };
        if delivered {
            self.delivered += 1;
            self.last_delivered = Some(answer.ended);
        } else {
            self.failed += 1;
        }
        self.slowest_answer = self
            .slowest_answer
            .into_iter()
            .chain([answer])
            .max_by_key(Answer::longest_wait);
    }
}

/// The times of one request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Answer {
    /// The thread's previous read of the connection, at which the request had not
    /// arrived. Nothing tells the thread when it did arrive.
    pub(crate) asked_after: Instant,
    /// When the thread saw the request.
    pub(crate) seen: Instant,
    /// When the pipe was closed, whether or not everything was delivered.
    pub(crate) ended: Instant,
}

impl Answer {
    /// The longest that the reader can have waited.
    pub(crate) fn longest_wait(&self) -> Duration {
        self.ended - self.asked_after
    }
}

/// Why an offer is no longer on the clipboard.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum OfferEnd {
    /// Something else was copied, or the clipboard was cleared.
    Replaced,
    /// The connection to the compositor failed.
    Lost(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct OfferStatus {
    /// In the order of the offered formats.
    pub(crate) formats: Vec<FormatUse>,
    pub(crate) end: Option<OfferEnd>,
    checks_answered: u64,
}

/// Formats that this process has put on the clipboard. Dropping it takes them
/// off again. Readers that have already asked get [`LAST_READERS`] to finish.
pub(crate) struct ActiveOffer {
    status: watch::Receiver<OfferStatus>,
    /// Each byte asks for a check. Closing it withdraws the offer.
    control: UnixStream,
    checks_sent: u64,
    offered_at: Instant,
}

impl ActiveOffer {
    /// A time just before the compositor was asked to set the clipboard, so
    /// before any client could see the offer.
    pub(crate) fn offered_at(&self) -> Instant {
        self.offered_at
    }

    pub(crate) fn status(&self) -> OfferStatus {
        self.status.borrow().clone()
    }

    /// Whether nothing has replaced the offer, as far as the compositor has said.
    /// This asks nobody, so it does not wait.
    pub(crate) fn is_current(&self) -> bool {
        self.status.borrow().end.is_none()
    }

    /// Wait until `done`, or until the offer ends, whichever comes first.
    pub(crate) async fn wait_until(
        &mut self,
        limit: Duration,
        done: impl Fn(&OfferStatus) -> bool,
    ) -> Result<OfferStatus> {
        let ready = self
            .status
            .wait_for(|status| status.end.is_some() || done(status));
        let status = tokio::time::timeout(limit, ready)
            .await
            .context("the clipboard did not get there in time")?
            .context("the clipboard thread stopped")?;
        Ok(status.clone())
    }

    /// Ask the compositor whether the offer is still on the clipboard. The
    /// answer covers everything that happened before the question.
    pub(crate) async fn check_current(&mut self, limit: Duration) -> Result<bool> {
        if !self.is_current() {
            return Ok(false);
        }
        if let Err(error) = self.control.write_all(&[0]) {
            // The thread closes its end only after it has published the end.
            ensure!(!self.is_current(), "failed to ask the compositor: {error}");
            return Ok(false);
        }
        self.checks_sent += 1;
        let number = self.checks_sent;
        let answered = |status: &OfferStatus| status.checks_answered >= number;
        Ok(self.wait_until(limit, answered).await?.end.is_none())
    }
}
