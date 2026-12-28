//! The clipboard, through the compositor's data-control protocol:
//! `ext-data-control-v1`, or `wlr-data-control-unstable-v1` where only that is
//! offered. Data-control clients need no window and no focus.
//!
//! This module knows formats and bytes. A mark for a particular clipboard manager
//! is one more [`Format`] that the caller adds, and a [`Guard`] ties the other
//! formats to it. Of the formats' meanings it only knows which ones can be left
//! out beside a [`PNG`], and which are no content: [`X11_PROTOCOL_NAMES`] and
//! [`ONLY_REPLACE_EMPTY`]. It leaves the primary selection (middle-click paste)
//! alone.

mod io;
mod protocol;

#[cfg(test)]
mod fake_compositor;
#[cfg(test)]
mod tests;

pub(crate) use io::wayland_socket;

use anyhow::{bail, ensure, Context, Result};
use protocol::{Device, Manager, Offer};
use std::{
    collections::HashMap,
    fmt,
    fs::File,
    io::{pipe, ErrorKind, Read, Write},
    os::fd::{AsFd, OwnedFd},
    os::unix::net::UnixStream,
    sync::Arc,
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

/// The image encoding that makes others unnecessary.
const PNG: &str = "image/png";

/// Images that are more than another encoding of the [`PNG`] beside them, such as
/// a drawing or an animation. See [`is_more_than_png`].
const MORE_THAN_PNG: [&str; 8] = [
    "image/svg+xml",
    "image/svg+xml-compressed",
    "image/x-inkscape-svg",
    "image/gif",
    "image/x-emf",
    "image/x-wmf",
    "image/emf",
    "image/wmf",
];

/// What to keep beside a [`PNG`] if the limits allow it, the most useful first.
/// Qt's own format is mostly the same PNG again.
const OPTIONAL_BESIDE_PNG: [&str; 4] = [
    "application/x-qt-image",
    "image/x-xcf",
    "image/bmp",
    "image/jpeg",
];

/// Images whose names do not say so.
const ICONS: [&str; 2] = ["application/ico", "text/ico"];

/// What X11 clients ask the owner of a selection, next to its formats. Some
/// programs offer these names on Wayland, too. GTK 3 never finishes the answer to
/// SAVE_TARGETS, and then answers no other request until the next copy. DELETE
/// would ask the owner to delete what is selected.
const X11_PROTOCOL_NAMES: [&str; 7] = [
    "SAVE_TARGETS",
    "TARGETS",
    "MULTIPLE",
    "TIMESTAMP",
    "DELETE",
    "INSERT_SELECTION",
    "INSERT_PROPERTY",
];

/// Klipper adds this to what it puts on a clipboard that lost its owner. It tells
/// KWin to refuse those contents while the clipboard holds anything. So it is not
/// part of what was copied, and contents that are put back must not have it.
const ONLY_REPLACE_EMPTY: &str = "application/x-kde-onlyReplaceEmpty";

/// The last part of a read's time that optional formats do not get: one in this
/// many.
const OPTIONAL_READ_RESERVE: u32 = 8;

/// How often the thread reads the connection while an offer has a [`Guard`]. A
/// longer wait would look like a late answer to the next request.
const GUARDED_READ_INTERVAL: Duration = Duration::from_millis(100);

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
pub struct Format {
    pub mime_type: String,
    pub bytes: Vec<u8>,
}

/// Without the contents, which can be private.
impl fmt::Debug for Format {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} ({} bytes)", self.mime_type, self.bytes.len())
    }
}

/// Whether [`Clipboard::offer`] can offer this name.
fn is_usable(mime_type: &str) -> bool {
    (1..=MAX_MIME_TYPE_BYTES).contains(&mime_type.len()) && !mime_type.contains('\0')
}

/// Whether this name is no part of what was copied.
fn is_no_content(mime_type: &str) -> bool {
    mime_type == ONLY_REPLACE_EMPTY || X11_PROTOCOL_NAMES.contains(&mime_type)
}

/// Whether this is one of [`MORE_THAN_PNG`], also with parameters. LibreOffice
/// offers SVG as `image/svg+xml;windows_formatname="image/svg+xml"`.
fn is_more_than_png(mime_type: &str) -> bool {
    let name = mime_type.split(';').next().unwrap_or_default();
    let name = name.trim_matches(' ');
    let mut names = MORE_THAN_PNG.iter();
    names.any(|known| known.eq_ignore_ascii_case(name))
}

/// What a read does with a format, in the order in which it reads them. The last
/// two only apply if there is a [`PNG`] that is not empty.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Priority {
    Required,
    Png,
    MoreThanPng,
    /// The position in [`OPTIONAL_BESIDE_PNG`].
    Optional(usize),
    LeftOut,
}

impl Priority {
    fn beside_png(mime_type: &str) -> Self {
        let mut optional = OPTIONAL_BESIDE_PNG.iter();
        if let Some(position) = optional.position(|name| *name == mime_type) {
            Self::Optional(position)
        } else if mime_type == PNG {
            Self::Png
        } else if is_more_than_png(mime_type) {
            Self::MoreThanPng
        } else if mime_type.starts_with("image/") || ICONS.contains(&mime_type) {
            Self::LeftOut
        } else {
            Self::Required
        }
    }
}

/// Ties the formats of an offer to one of them, the mark. A clipboard manager
/// that asks for the mark, and gives up on it after some time, may then store the
/// other formats although the mark forbids it. So once an answer to a request for
/// the mark was late or was not taken, nobody gets the other formats any more.
/// The mark itself is always answered at once.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Guard {
    /// The mark's position in the offered formats.
    pub(crate) mark: usize,
    /// An answer is late if its [`Answer::longest_wait`] is longer than this.
    pub(crate) limit: Duration,
    /// Hold back the other formats until [`ActiveOffer::release`]. Readers that
    /// ask earlier wait for that.
    pub(crate) hold: bool,
}

/// A connection to the compositor's clipboard. Its methods block, each no longer
/// than its deadline.
pub(crate) struct Clipboard {
    connection: Connection,
    queue: EventQueue<State>,
    state: State,
    manager: Manager,
    device: Device,
    /// [`State::selections`] when the contents were last read.
    read_selections: Option<u64>,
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
    /// What the clipboard held before the last change, as [`Self::selections`] at
    /// that time. None if it was empty.
    replaced: Option<u64>,
    /// The device is no longer usable.
    finished: bool,
    /// The compositor dropped this client's selection, or never took it.
    cancelled: Option<Cancelled>,
    /// Requests for the data of this client's selection.
    requests: Vec<(String, OwnedFd)>,
    roundtrips_started: u64,
    roundtrips_done: u64,
    /// How this client's offer went on the clipboard.
    taking: Option<Taking>,
}

/// An offer's way onto the clipboard. The compositor reports the clipboard to
/// every client, so also to the one that set it. Only that shows that it took the
/// offer: one that it refuses is just cancelled, like one that was replaced.
struct Taking {
    /// The roundtrips right before and after the request to set the offer.
    before: u64,
    after: u64,
    /// [`State::selections`] at the end of the first one.
    selections_before: u64,
    /// [`State::selections`] when the caller last knew what was on the clipboard.
    known_selections: u64,
    /// The names in the offer, as the compositor would report them.
    mime_types: Vec<String>,
    result: Option<Taken>,
}

/// The state of the clipboard when the compositor cancelled the offer.
#[derive(Clone, Copy)]
struct Cancelled {
    /// [`State::looks_set`] at that time. So after a refusal, another copy with
    /// exactly the offer's names can pass for the offer.
    looked_set: bool,
    /// [`State::replaced`] at that time.
    replaced: Option<u64>,
}

/// What the compositor did with an offer.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Taken {
    Set(Replaced),
    Refused,
}

/// What the clipboard held when the compositor set an offer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Replaced {
    /// Nothing. It may have been cleared since the caller last asked the
    /// compositor about it.
    Nothing,
    /// The same as when the caller last asked.
    Known,
    /// A copy that was made since then, and is lost.
    NewerCopy,
}

/// The names of an offer's formats, each once and without those that are no
/// content.
#[derive(Default)]
struct MimeTypes {
    names: Vec<String>,
    /// There were more than [`MAX_FORMATS`]. The rest are not kept.
    too_many: bool,
}

impl MimeTypes {
    fn add(&mut self, mime_type: String) {
        if is_no_content(&mime_type) || self.names.contains(&mime_type) {
            return;
        }
        if self.names.len() < MAX_FORMATS {
            self.names.push(mime_type);
        } else {
            self.too_many = true;
        }
    }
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
        if let Some(mime_types) = self.introduced.get_mut(offer) {
            mime_types.add(mime_type);
        }
    }

    fn select(&mut self, offer: Option<Offer>) {
        let selection = offer.map(|offer| {
            let mime_types = self.introduced.remove(&offer.id()).unwrap_or_default();
            (offer, mime_types)
        });
        self.replaced = self.selection.is_some().then_some(self.selections);
        if let Some((old, _)) = std::mem::replace(&mut self.selection, selection) {
            old.destroy();
        }
        self.selections += 1;
    }

    fn end_roundtrip(&mut self, number: u64) {
        self.roundtrips_done = number;
        if let Some(taking) = &mut self.taking {
            if taking.before == number {
                taking.selections_before = self.selections;
            }
        }
    }

    /// Whether the clipboard holds formats with the names of this client's offer,
    /// in any order. Nothing else tells a client whose formats these are.
    fn looks_set(&self) -> bool {
        let (Some((_, offered)), Some(taking)) = (&self.selection, &self.taking) else {
            return false;
        };
        // Neither list has a name twice.
        !offered.too_many
            && offered.names.len() == taking.mime_types.len()
            && taking
                .mime_types
                .iter()
                .all(|name| offered.names.contains(name))
    }

    /// Find out what became of this client's offer, once the compositor has
    /// handled the request.
    fn judge_offer(&mut self) {
        let looks_set = self.looks_set();
        let Some(taking) = &mut self.taking else {
            return;
        };
        if taking.result.is_some() || self.roundtrips_done < taking.after {
            return;
        }
        // This client's own offer, and what has already replaced it.
        let expected = 1 + u64::from(self.cancelled.is_some());
        let is_complete = self.selections - taking.selections_before >= expected;
        // Its offer is the last change, or was until the cancellation.
        let replaced = match self.cancelled {
            None if is_complete && looks_set => self.replaced,
            // Something else can change the clipboard before the offer is set.
            None => return,
            Some(cancelled) if is_complete && cancelled.looked_set => cancelled.replaced,
            Some(_) => {
                taking.result = Some(Taken::Refused);
                return;
            }
        };
        taking.result = Some(Taken::Set(match replaced {
            None => Replaced::Nothing,
            Some(copy) if copy > taking.known_selections => Replaced::NewerCopy,
            Some(_) => Replaced::Known,
        }));
    }

    /// The compositor says this before it reports what comes next.
    fn cancel(&mut self) {
        // It may have set the offer some time ago.
        self.judge_offer();
        self.cancelled = Some(Cancelled {
            looked_set: self.looks_set(),
            replaced: self.replaced,
        });
    }

    /// None until the compositor has set the offer.
    fn replaced_by_offer(&self) -> Option<Replaced> {
        match self.taking.as_ref()?.result? {
            Taken::Set(replaced) => Some(replaced),
            Taken::Refused => None,
        }
    }

    /// Why this client's offer is not on the clipboard any more. While the reason
    /// for a cancellation is not known yet, this waits for it.
    fn offer_end(&self) -> Option<OfferEnd> {
        let taken = self.taking.as_ref()?.result?;
        self.cancelled.is_some().then_some(match taken {
            Taken::Set(_) => OfferEnd::Replaced,
            Taken::Refused => OfferEnd::Refused,
        })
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
            read_selections: None,
        })
    }

    /// The names of the clipboard's formats, without reading any. Only the first
    /// [`MAX_FORMATS`] are known.
    pub(crate) fn mime_types(&mut self, deadline: Instant) -> Result<Vec<String>> {
        self.roundtrip(deadline)?;
        let selection = self.state.selection.as_ref();
        Ok(selection.map_or_else(Vec::new, |(_, mime_types)| mime_types.names.clone()))
    }

    /// Whether the clipboard may hold something other than what [`Self::read`]
    /// last returned. A copy of the same contents counts as a change.
    pub(crate) fn changed_since_read(&mut self, deadline: Instant) -> Result<bool> {
        self.roundtrip(deadline)?;
        Ok(self.read_selections != Some(self.state.selections))
    }

    /// The clipboard's contents in every offered format, in the offered order.
    /// An empty clipboard has none. If the clipboard changes meanwhile, this
    /// reads the new contents instead.
    ///
    /// It fails if the contents exceed `max_bytes` or do not arrive in time, with
    /// one exception. A desktop can offer one image in dozens of encodings, which
    /// its owner makes on request, and that can take a minute. So if there is a
    /// [`PNG`] that is not empty, this does not ask for most of the others. It
    /// reads [`OPTIONAL_BESIDE_PNG`] last. The first of these that hits a limit ends
    /// the read, and is left out with those after it.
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
                self.read_selections = formats.is_ok().then_some(selections);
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
        let names = &mime_types.names;
        // They could not be put back.
        ensure!(
            names.iter().all(|name| is_usable(name)),
            "the clipboard offers an unusable MIME type"
        );
        let has_png = names.iter().any(|name| name == PNG);
        let priority = |name: &str| match has_png {
            true => Priority::beside_png(name),
            false => Priority::Required,
        };
        let mut order: Vec<_> = names.iter().map(|name| priority(name)).zip(0..).collect();
        order.sort();
        // Leaves time to check that the clipboard has not changed.
        let optional_deadline =
            deadline - deadline.saturating_duration_since(Instant::now()) / OPTIONAL_READ_RESERVE;
        let mut left = max_bytes;
        let mut contents = vec![None; names.len()];
        let mut has_picture = false;
        for (priority, index) in order {
            let name: &String = &names[index];
            let optional = has_picture && priority > Priority::MoreThanPng;
            if optional && priority == Priority::LeftOut {
                break;
            }
            let deadline = if optional {
                optional_deadline
            } else {
                deadline
            };
            match self.read_format(offer, name, left, deadline) {
                Ok(bytes) => {
                    has_picture |= priority == Priority::Png && !bytes.is_empty();
                    left -= bytes.len();
                    contents[index] = Some(bytes);
                }
                Err(error) if optional && error.is::<io::LimitHit>() => break,
                Err(error) => {
                    return Err(error)
                        .with_context(|| format!("failed to read the clipboard as {name}"))
                }
            }
        }
        let formats = names.iter().zip(contents).filter_map(|(name, bytes)| {
            Some(Format {
                mime_type: name.clone(),
                bytes: bytes?,
            })
        });
        Ok(formats.collect())
    }

    fn read_format(
        &self,
        offer: &Offer,
        mime_type: &str,
        max_bytes: usize,
        deadline: Instant,
    ) -> Result<Vec<u8>> {
        let (reader, writer) = pipe().context("failed to create a pipe")?;
        offer.receive(mime_type, writer.as_fd());
        flush(&self.queue)?;
        drop(writer);
        io::read_to_end(reader.into(), max_bytes, deadline)
    }

    fn roundtrip(&mut self, deadline: Instant) -> Result<()> {
        roundtrip(&self.connection, &mut self.queue, &mut self.state, deadline)?;
        ensure!(!self.state.finished, SEAT_GONE);
        Ok(())
    }

    /// Put `formats` on the clipboard, replacing what is there. A thread of its
    /// own answers requests for them, so a busy or blocked caller delays no
    /// reader. This returns before the compositor has the offer: use
    /// [`ActiveOffer::wait_until_set`] to wait for that.
    ///
    /// The offer can replace a copy that was made since the last call of another
    /// method. The status then says so.
    pub(crate) fn offer(
        self,
        formats: impl Into<Arc<[Format]>>,
        guard: Option<Guard>,
    ) -> Result<ActiveOffer> {
        let formats = formats.into();
        ensure!(
            (1..=MAX_FORMATS).contains(&formats.len()),
            "cannot offer {} formats",
            formats.len()
        );
        ensure!(
            formats.iter().all(|format| is_usable(&format.mime_type)),
            "cannot offer an unusable MIME type"
        );
        ensure!(
            guard.is_none_or(|guard| guard.mark < formats.len()),
            "the mark is not one of the offered formats"
        );
        let (control, thread_control) =
            UnixStream::pair().context("failed to create the offer's control socket")?;
        control.set_nonblocking(true)?;
        thread_control.set_nonblocking(true)?;
        let (sender, status) = watch::channel(OfferStatus {
            formats: vec![FormatUse::default(); formats.len()],
            access: Access::initial(guard),
            replaced: None,
            end: None,
            checks_answered: 0,
        });
        std::thread::Builder::new()
            .name("clipboard-offer".to_string())
            .spawn(move || {
                // Declared first, so dropped last: a failed write to it means
                // that the end of the offer has been published.
                let mut control = thread_control;
                let publisher = Publisher(sender);
                if let Err(error) = serve(self, &formats, guard, &mut control, &publisher) {
                    publisher.end(OfferEnd::Lost(format!("{error:#}")));
                }
            })
            .context("failed to start the clipboard thread")?;
        Ok(ActiveOffer {
            status,
            control,
            checks_sent: 0,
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
    sent: usize,
    last_progress: Instant,
}

impl Transfer {
    /// Let the reader wait. Returns an error if it left.
    fn hold(&mut self) -> std::io::Result<()> {
        // It is not the one that stalls.
        self.last_progress = Instant::now();
        if io::reader_is_gone(&self.file)? {
            return Err(ErrorKind::BrokenPipe.into());
        }
        Ok(())
    }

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

/// The clients that asked for formats of an offer, and what they may have.
struct Readers<'a> {
    formats: &'a [Format],
    guard: Option<Guard>,
    access: Access,
    uses: Vec<FormatUse>,
    transfers: Vec<Transfer>,
}

enum Turn {
    Now,
    /// After the caller has released it.
    Release,
    /// After the mark, whose answer decides about it.
    Mark,
    Never,
}

impl<'a> Readers<'a> {
    fn new(formats: &'a [Format], guard: Option<Guard>) -> Self {
        Self {
            formats,
            guard,
            access: Access::initial(guard),
            uses: vec![FormatUse::default(); formats.len()],
            transfers: Vec::new(),
        }
    }

    fn is_mark(&self, format: usize) -> bool {
        self.guard.is_some_and(|guard| guard.mark == format)
    }

    /// Some of the mark is still on its way to a client.
    fn mark_is_open(&self) -> bool {
        self.transfers.iter().any(|t| self.is_mark(t.format))
    }

    /// When a reader of this format gets data.
    fn turn(&self, format: usize, mark_is_open: bool) -> Turn {
        match self.access {
            _ if self.is_mark(format) => Turn::Now,
            Access::Refused => Turn::Never,
            Access::Held => Turn::Release,
            Access::Open if mark_is_open => Turn::Mark,
            Access::Open => Turn::Now,
        }
    }

    /// Take a request that had not arrived by `asked_after`.
    fn accept(&mut self, mime_type: &str, fd: OwnedFd, asked_after: Instant) {
        let mut formats = self.formats.iter();
        // Without a format, dropping fd tells the reader that there is nothing.
        let Some(format) = formats.position(|format| format.mime_type == mime_type) else {
            return;
        };
        self.uses[format].requested += 1;
        match io::nonblocking(fd) {
            Ok(file) => self.transfers.push(Transfer {
                file,
                format,
                asked_after,
                sent: 0,
                last_progress: Instant::now(),
            }),
            Err(_) => self.end(format, asked_after, false),
        }
    }

    /// Give each reader what fits. `ended` means that the offer is no longer on
    /// the clipboard, and `cut_off` that nobody gets more time.
    fn answer(&mut self, ended: bool, cut_off: bool) {
        // The answer to the mark decides about the others.
        self.answer_formats(true, ended, cut_off);
        self.answer_formats(false, ended, cut_off);
    }

    fn answer_formats(&mut self, marks: bool, ended: bool, cut_off: bool) {
        let mark_is_open = self.mark_is_open();
        for mut transfer in std::mem::take(&mut self.transfers) {
            if self.is_mark(transfer.format) != marks {
                self.transfers.push(transfer);
                continue;
            }
            let progress = match self.turn(transfer.format, mark_is_open) {
                // Nothing can release it any more.
                Turn::Release if ended => Err(ErrorKind::PermissionDenied.into()),
                Turn::Release | Turn::Mark => transfer.hold().map(|()| false),
                Turn::Now => transfer.advance(&self.formats[transfer.format].bytes),
                Turn::Never => Err(ErrorKind::PermissionDenied.into()),
            };
            let delivered = match progress {
                Ok(false) if !cut_off => {
                    self.transfers.push(transfer);
                    continue;
                }
                Ok(done) => done,
                Err(_) => false,
            };
            // Tells the reader that this was all.
            drop(transfer.file);
            self.end(transfer.format, transfer.asked_after, delivered);
        }
    }

    fn end(&mut self, format: usize, asked_after: Instant, delivered: bool) {
        let answer = Answer {
            asked_after,
            ended: Instant::now(),
        };
        self.uses[format].add(answer, delivered);
        if let Some(guard) = self.guard {
            let in_time = delivered && answer.longest_wait() <= guard.limit;
            if format == guard.mark && !in_time {
                self.access = Access::Refused;
            }
        }
    }

    fn poll_fds(&self) -> impl Iterator<Item = libc::pollfd> + '_ {
        let mark_is_open = self.mark_is_open();
        self.transfers.iter().map(move |transfer| {
            let events = match self.turn(transfer.format, mark_is_open) {
                Turn::Now => libc::POLLOUT,
                // Without an event to wait for, poll still tells when a reader
                // leaves.
                _ => 0,
            };
            io::poll_fd(&transfer.file, events)
        })
    }
}

/// Offer `formats` and answer requests for them until another client's selection
/// replaces them or the handle is dropped, and the last reader is done or has
/// had [`LAST_READERS`] to finish.
fn serve(
    clipboard: Clipboard,
    formats: &[Format],
    guard: Option<Guard>,
    control: &mut UnixStream,
    publisher: &Publisher,
) -> Result<()> {
    let Clipboard {
        connection,
        mut queue,
        mut state,
        manager,
        device,
        ..
    } = clipboard;
    let names = formats.iter().map(|format| format.mime_type.as_str());
    let mut offered = MimeTypes::default();
    names.clone().for_each(|name| offered.add(name.to_string()));
    let source = manager.source(names, &queue.handle());
    let before = start_roundtrip(&connection, &queue, &mut state);
    device.set_selection(&source);
    let after = start_roundtrip(&connection, &queue, &mut state);
    state.taking = Some(Taking {
        before,
        after,
        selections_before: state.selections,
        known_selections: state.selections,
        mime_types: offered.names,
        result: None,
    });

    // Checks are numbered from 1, after the roundtrips that came before.
    let earlier_roundtrips = state.roundtrips_started;
    let mut readers = Readers::new(formats, guard);
    let mut withdrawn = false;
    let mut cut_off_at = None;
    // Nobody can have asked before the compositor has the offer.
    let mut previous_read = Instant::now();
    let mut last_read = previous_read;
    loop {
        dispatch(&mut queue, &mut state)?;
        state.judge_offer();
        for (mime_type, fd) in state.requests.drain(..) {
            readers.accept(&mime_type, fd, previous_read);
        }
        let end = state.offer_end();
        let ended = end.is_some() || withdrawn;
        if ended {
            cut_off_at.get_or_insert_with(|| Instant::now() + LAST_READERS);
        }
        readers.answer(ended, cut_off_at.is_some_and(|at| Instant::now() >= at));
        publisher.publish(OfferStatus {
            formats: readers.uses.clone(),
            access: readers.access,
            replaced: state.replaced_by_offer(),
            end,
            checks_answered: state.roundtrips_done.saturating_sub(earlier_roundtrips),
        });
        if ended && readers.transfers.is_empty() {
            return Ok(());
        }
        ensure!(state.cancelled.is_some() || !state.finished, SEAT_GONE);

        let mut fds = vec![io::poll_fd(control, libc::POLLIN)];
        if withdrawn {
            // Its hang-up would end every wait at once. poll skips a negative fd.
            fds[0].fd = -1;
        }
        fds.extend(readers.poll_fds());
        let deadlines = readers.transfers.iter().map(Transfer::give_up_at);
        let next_read = guard.map(|_| Instant::now() + GUARDED_READ_INTERVAL);
        let deadline = deadlines.chain(cut_off_at).chain(next_read).min();
        if let Some(read_at) = wait(&queue, &mut fds, deadline)? {
            previous_read = std::mem::replace(&mut last_read, read_at);
        }

        if fds[0].revents != 0 {
            let mut orders = [0; 16];
            match control.read(&mut orders) {
                Ok(0) => {
                    withdrawn = true;
                    source.destroy();
                }
                Ok(count) => {
                    for &order in &orders[..count] {
                        match order {
                            RELEASE if readers.access == Access::Held => {
                                readers.access = Access::Open;
                            }
                            RELEASE => {}
                            REFUSE => readers.access = Access::Refused,
                            _ => {
                                start_roundtrip(&connection, &queue, &mut state);
                            }
                        }
                    }
                }
                Err(error) if io::should_retry(&error) => {}
                Err(error) => return Err(error).context("lost the offer's control socket"),
            }
        }
    }
}

/// The bytes that [`ActiveOffer`] sends to the thread. Closing the socket
/// withdraws the offer.
const CHECK: u8 = 0;
const RELEASE: u8 = 1;
const REFUSE: u8 = 2;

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
    /// The reader left, stalled, or was cut off or refused.
    pub(crate) failed: u32,
    /// Of all answers so far, the one that may have kept its reader waiting
    /// longest.
    pub(crate) slowest_answer: Option<Answer>,
}

impl FormatUse {
    fn add(&mut self, answer: Answer, delivered: bool) {
        if delivered {
            self.delivered += 1;
        } else {
            self.failed += 1;
        }
        let slowest = self.slowest_answer.into_iter().chain([answer]);
        self.slowest_answer = slowest.max_by_key(Answer::longest_wait);
    }
}

/// The times of one request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Answer {
    /// The thread's previous read of the connection, at which the request had not
    /// arrived. Nothing tells the thread when it did arrive.
    pub(crate) asked_after: Instant,
    /// When the pipe was closed, whether or not everything was delivered.
    pub(crate) ended: Instant,
}

impl Answer {
    /// The longest that the reader can have waited.
    pub(crate) fn longest_wait(&self) -> Duration {
        self.ended - self.asked_after
    }
}

/// Whether readers get the formats that a [`Guard`] ties to the mark.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Access {
    /// They wait.
    Held,
    Open,
    /// They get nothing, and that is final.
    Refused,
}

impl Access {
    fn initial(guard: Option<Guard>) -> Self {
        if guard.is_some_and(|guard| guard.hold) {
            Self::Held
        } else {
            Self::Open
        }
    }
}

/// Why an offer is no longer on the clipboard.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum OfferEnd {
    /// Something else was copied, or the clipboard was cleared.
    Replaced,
    /// The compositor never set it, and the clipboard is as it was.
    Refused,
    /// The connection to the compositor failed.
    Lost(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct OfferStatus {
    /// In the order of the offered formats.
    pub(crate) formats: Vec<FormatUse>,
    pub(crate) access: Access,
    /// None until the offer is set.
    pub(crate) replaced: Option<Replaced>,
    pub(crate) end: Option<OfferEnd>,
    checks_answered: u64,
}

/// Formats that this process has put on the clipboard. Dropping it takes them
/// off again. Readers that have already asked get [`LAST_READERS`] to finish.
pub(crate) struct ActiveOffer {
    status: watch::Receiver<OfferStatus>,
    /// Carries orders to the thread, a byte each.
    control: UnixStream,
    checks_sent: u64,
}

impl ActiveOffer {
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

    /// Wait until the compositor has set the offer. Returns what that replaced.
    pub(crate) async fn wait_until_set(&mut self, limit: Duration) -> Result<Replaced> {
        let is_set = |status: &OfferStatus| status.replaced.is_some();
        let status = self.wait_until(limit, is_set).await?;
        match (status.replaced, status.end) {
            (Some(replaced), _) => Ok(replaced),
            (None, Some(OfferEnd::Lost(error))) => {
                bail!("the compositor did not set the clipboard: {error}")
            }
            (None, _) => bail!("the compositor refused to set the clipboard"),
        }
    }

    /// Let readers have the formats that were held back. This does nothing if they
    /// are already refused.
    pub(crate) fn release(&mut self) -> Result<()> {
        self.order(RELEASE)
    }

    /// From now on, give readers only the mark.
    pub(crate) fn refuse(&mut self) -> Result<()> {
        self.order(REFUSE)
    }

    /// Once the offer has ended, orders have no effect.
    fn order(&mut self, order: u8) -> Result<()> {
        if let Err(error) = self.control.write_all(&[order]) {
            // The thread closes its end only after it has published the end.
            ensure!(!self.is_current(), "lost the clipboard thread: {error}");
        }
        Ok(())
    }

    /// Wait until the offer has ended and its last reader is done or cut off.
    pub(crate) async fn finished(mut self) {
        while self.status.changed().await.is_ok() {}
    }

    /// Ask the compositor whether the offer is still on the clipboard. The
    /// answer covers everything that happened before the question.
    pub(crate) async fn check_current(&mut self, limit: Duration) -> Result<bool> {
        if !self.is_current() {
            return Ok(false);
        }
        self.order(CHECK)?;
        self.checks_sent += 1;
        let number = self.checks_sent;
        let answered = |status: &OfferStatus| status.checks_answered >= number;
        Ok(self.wait_until(limit, answered).await?.end.is_none())
    }
}
