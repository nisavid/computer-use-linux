//! A compositor that only has a seat and a clipboard. It runs on its own thread
//! and talks to clients over socket pairs or a private socket, so no desktop is
//! involved.

use std::{
    fs::File,
    io::{pipe, ErrorKind, Write},
    os::fd::{AsFd, OwnedFd},
    os::unix::net::{UnixListener, UnixStream},
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::Sender,
        Arc, Mutex, MutexGuard,
    },
    thread::{sleep, spawn, JoinHandle},
    time::{Duration, Instant},
};
use wayland_protocols::ext::data_control::v1::server as ext;
use wayland_protocols_wlr::data_control::v1::server as wlr;
use wayland_server::{
    backend::{ClientData, ClientId, ObjectId},
    protocol::wl_seat::{self, WlSeat},
    Client, DataInit, Dispatch, Display, DisplayHandle, GlobalDispatch, New, Resource,
};

use ext::ext_data_control_device_v1::ExtDataControlDeviceV1 as ExtDevice;
use ext::ext_data_control_manager_v1::ExtDataControlManagerV1 as ExtManager;
use ext::ext_data_control_offer_v1::ExtDataControlOfferV1 as ExtOffer;
use ext::ext_data_control_source_v1::ExtDataControlSourceV1 as ExtSource;
use wlr::zwlr_data_control_device_v1::ZwlrDataControlDeviceV1 as WlrDevice;
use wlr::zwlr_data_control_manager_v1::ZwlrDataControlManagerV1 as WlrManager;
use wlr::zwlr_data_control_offer_v1::ZwlrDataControlOfferV1 as WlrOffer;
use wlr::zwlr_data_control_source_v1::ZwlrDataControlSourceV1 as WlrSource;

const WAIT: Duration = Duration::from_secs(5);

/// What another application puts on the clipboard.
pub(super) type Copied = Vec<(String, Vec<u8>)>;

pub(super) fn copied(formats: &[(&str, &[u8])]) -> Copied {
    let owned = |(mime_type, bytes): &(&str, &[u8])| (mime_type.to_string(), bytes.to_vec());
    formats.iter().map(owned).collect()
}

enum Device {
    Ext(ExtDevice),
    Wlr(WlrDevice),
}

#[derive(Clone)]
enum Source {
    Ext(ExtSource),
    Wlr(WlrSource),
}

impl Source {
    fn id(&self) -> ObjectId {
        match self {
            Self::Ext(source) => source.id(),
            Self::Wlr(source) => source.id(),
        }
    }

    fn cancelled(&self) {
        match self {
            Self::Ext(source) => source.cancelled(),
            Self::Wlr(source) => source.cancelled(),
        }
    }
}

#[derive(Default)]
enum Selection {
    #[default]
    Empty,
    Application(Copied),
    Client(Source),
}

#[derive(Default)]
struct World {
    devices: Vec<Device>,
    /// The formats of every source that a client created.
    sources: Vec<(ObjectId, Vec<String>)>,
    selection: Selection,
    /// How often the clipboard has changed.
    copies: u64,
    /// How often it became empty because its owner withdrew or left.
    withdrawals: u64,
    /// Another application copies this while a client reads the clipboard.
    copy_during_read: Option<Copied>,
    /// Other applications change the clipboard to these right before and after a
    /// client's next offer.
    changes_before_offer: Vec<Selection>,
    changes_after_offer: Vec<Selection>,
    /// A client's next offer is handled this much later than what comes after it.
    offer_delay: Option<Duration>,
    delayed_offer: Option<(Instant, Option<Source>)>,
    /// The application that owns the clipboard does not answer, or not for one
    /// format. Its pipes are kept open here.
    owner_is_stuck: bool,
    stuck_mime_type: Option<String>,
    /// Once a client asks for this format, the owner answers nothing any more.
    blocking_mime_type: Option<String>,
    unanswered: Vec<OwnedFd>,
    /// Clients get the names of the formats in the opposite order.
    names_are_reversed: bool,
    /// Which protocols clients have bound.
    bound: Vec<&'static str>,
    /// The formats that clients asked for.
    received: Vec<String>,
    live_offers: usize,
    watcher: Option<Sender<Change>>,
}

/// The clipboard has changed.
#[derive(Debug, PartialEq, Eq)]
pub(super) struct Change {
    pub(super) mime_types: Vec<String>,
    /// A client offers it, and not another application.
    pub(super) by_client: bool,
}

const PRIMARY: &str = "text/x-primary";

/// Klipper adds this to what it puts on a clipboard that lost its owner.
pub(super) const ONLY_REPLACE_EMPTY: &str = "application/x-kde-onlyReplaceEmpty";

impl World {
    fn mime_types(&self) -> Vec<String> {
        match &self.selection {
            Selection::Empty => Vec::new(),
            Selection::Application(copied) => copied.iter().map(|(name, _)| name.clone()).collect(),
            Selection::Client(source) => self.source_mime_types(source),
        }
    }

    fn source_mime_types(&self, source: &Source) -> Vec<String> {
        let mut sources = self.sources.iter();
        let found = sources.find(|(id, _)| *id == source.id());
        found.map_or_else(Vec::new, |(_, mime_types)| mime_types.clone())
    }

    fn handle_delayed_offer(&mut self, dh: &DisplayHandle) {
        if let Some((_, source)) = self.delayed_offer.take_if(|(at, _)| Instant::now() >= *at) {
            self.offer(source, dh);
        }
    }

    /// A client sets the clipboard.
    fn offer(&mut self, source: Option<Source>, dh: &DisplayHandle) {
        if let Some(delay) = self.offer_delay.take() {
            self.delayed_offer = Some((Instant::now() + delay, source));
            return;
        }
        for next in std::mem::take(&mut self.changes_before_offer) {
            self.select(next, dh);
        }
        match source {
            // As KWin does. It also cancels it if the clipboard is empty because
            // an owner that still runs has cleared it.
            Some(source)
                if !matches!(self.selection, Selection::Empty)
                    && self
                        .source_mime_types(&source)
                        .iter()
                        .any(|name| name == ONLY_REPLACE_EMPTY) =>
            {
                source.cancelled();
            }
            source => self.select(source.map_or(Selection::Empty, Selection::Client), dh),
        }
        for next in std::mem::take(&mut self.changes_after_offer) {
            self.select(next, dh);
        }
    }

    fn report_change(&self) {
        if let Some(watcher) = &self.watcher {
            let _ = watcher.send(Change {
                mime_types: self.mime_types(),
                by_client: matches!(self.selection, Selection::Client(_)),
            });
        }
    }

    fn select(&mut self, selection: Selection, dh: &DisplayHandle) {
        if let Selection::Client(old) = std::mem::replace(&mut self.selection, selection) {
            old.cancelled();
        }
        self.announce_change(dh);
    }

    /// Tell every client what is on the clipboard now.
    fn announce_change(&mut self, dh: &DisplayHandle) {
        self.copies += 1;
        for index in 0..self.devices.len() {
            self.announce(index, dh);
        }
        self.report_change();
    }

    fn announce(&mut self, index: usize, dh: &DisplayHandle) {
        let mut mime_types = self.mime_types();
        if self.names_are_reversed {
            mime_types.reverse();
        }
        let empty = matches!(self.selection, Selection::Empty);
        let copy = Some(self.copies);
        macro_rules! announce {
            ($device:expr, $offer:ty) => {{
                let Some(client) = $device.client() else {
                    return;
                };
                let offer = (!empty).then(|| {
                    let offer = client.create_resource::<$offer, _, World>(dh, 1, copy);
                    let offer = offer.unwrap();
                    $device.data_offer(&offer);
                    mime_types.into_iter().for_each(|name| offer.offer(name));
                    offer
                });
                $device.selection(offer.as_ref());
                self.live_offers += usize::from(offer.is_some());
            }};
        }
        match &self.devices[index] {
            Device::Ext(device) => announce!(device, ExtOffer),
            Device::Wlr(device) => announce!(device, WlrOffer),
        }
    }

    /// A client reads the clipboard.
    fn receive(&mut self, mime_type: &str, fd: OwnedFd, dh: &DisplayHandle) {
        self.received.push(mime_type.to_string());
        self.owner_is_stuck |= self.blocking_mime_type.as_deref() == Some(mime_type);
        if self.owner_is_stuck || self.stuck_mime_type.as_deref() == Some(mime_type) {
            self.unanswered.push(fd);
            return;
        }
        match &self.selection {
            Selection::Empty => {}
            Selection::Application(copied) => {
                let (_, bytes) = copied.iter().find(|(name, _)| name == mime_type).unwrap();
                let bytes = bytes.clone();
                if let Some(next) = self.copy_during_read.take() {
                    // The old owner stops halfway.
                    match File::from(fd).write_all(&bytes[..bytes.len() / 2]) {
                        Err(error) if error.kind() == ErrorKind::BrokenPipe => {}
                        result => result.unwrap(),
                    }
                    self.select(Selection::Application(next), dh);
                } else {
                    // The contents can be larger than the pipe's buffer.
                    spawn(move || File::from(fd).write_all(&bytes));
                }
            }
            Selection::Client(source) => send(source, mime_type, fd),
        }
    }
}

fn send(source: &Source, mime_type: &str, fd: OwnedFd) {
    match source {
        Source::Ext(source) => source.send(mime_type.to_string(), fd.as_fd()),
        Source::Wlr(source) => source.send(mime_type.to_string(), fd.as_fd()),
    }
}

/// Returns the end to read.
fn ask(source: &Source, mime_type: &str) -> File {
    let (reader, writer) = pipe().unwrap();
    send(source, mime_type, writer.into());
    File::from(OwnedFd::from(reader))
}

struct Inner {
    display: Display<World>,
    world: World,
    listener: Option<UnixListener>,
    frozen: bool,
}

pub(super) struct FakeCompositor {
    inner: Arc<Mutex<Inner>>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Drop for FakeCompositor {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum Protocols {
    Ext,
    Wlr,
    Both,
    Neither,
}

struct NoClientData;

impl ClientData for NoClientData {}

impl FakeCompositor {
    pub(super) fn start(protocols: Protocols) -> Self {
        let display = Display::<World>::new().unwrap();
        let dh = display.handle();
        dh.create_global::<World, WlSeat, ()>(1, ());
        // The older protocol comes first, so taking the first one would fail.
        if matches!(protocols, Protocols::Wlr | Protocols::Both) {
            dh.create_global::<World, WlrManager, ()>(2, ());
        }
        if matches!(protocols, Protocols::Ext | Protocols::Both) {
            dh.create_global::<World, ExtManager, ()>(1, ());
        }
        let inner = Arc::new(Mutex::new(Inner {
            display,
            world: World::default(),
            listener: None,
            frozen: false,
        }));
        let stop = Arc::new(AtomicBool::new(false));
        let thread = spawn({
            let (inner, stop) = (inner.clone(), stop.clone());
            move || {
                while !stop.load(Ordering::Relaxed) {
                    let mut guard = inner.lock().unwrap();
                    if !guard.frozen {
                        let Inner {
                            display,
                            world,
                            listener,
                            ..
                        } = &mut *guard;
                        // Nothing to accept is an error, too.
                        if let Some(Ok((client, _))) = listener.as_ref().map(UnixListener::accept) {
                            let data = Arc::new(NoClientData);
                            display.handle().insert_client(client, data).unwrap();
                        }
                        let _ = display.dispatch_clients(world);
                        world.handle_delayed_offer(&display.handle());
                        let _ = display.flush_clients();
                    }
                    drop(guard);
                    sleep(Duration::from_millis(1));
                }
            }
        });
        Self {
            inner,
            stop,
            thread: Some(thread),
        }
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap()
    }

    /// The client's end of a new connection.
    pub(super) fn connect(&self) -> UnixStream {
        let (client, server) = UnixStream::pair().unwrap();
        let mut dh = self.lock().display.handle();
        dh.insert_client(server, Arc::new(NoClientData)).unwrap();
        client
    }

    /// Let other processes connect at this path.
    pub(super) fn listen(&self, path: &Path) {
        let listener = UnixListener::bind(path).unwrap();
        listener.set_nonblocking(true).unwrap();
        self.lock().listener = Some(listener);
    }

    /// The process that owns the clipboard.
    pub(super) fn owner(&self) -> i32 {
        let inner = self.lock();
        let client = match &inner.world.selection {
            Selection::Client(Source::Ext(source)) => source.client(),
            Selection::Client(Source::Wlr(source)) => source.client(),
            _ => None,
        };
        let client = client.expect("no client owns the clipboard");
        client.get_credentials(&inner.display.handle()).unwrap().pid
    }

    /// Report every change of the clipboard from now on.
    pub(super) fn watch(&self, watcher: Sender<Change>) {
        self.lock().world.watcher = Some(watcher);
    }

    /// Another application copies something.
    pub(super) fn copy(&self, copied: Copied) {
        self.select(Selection::Application(copied));
    }

    pub(super) fn clear(&self) {
        self.select(Selection::Empty);
    }

    fn select(&self, selection: Selection) {
        let mut inner = self.lock();
        let dh = inner.display.handle();
        inner.world.select(selection, &dh);
    }

    pub(super) fn copy_during_next_read(&self, copied: Copied) {
        self.lock().world.copy_during_read = Some(copied);
    }

    pub(super) fn copy_before_next_offer(&self, copied: Copied) {
        let mut inner = self.lock();
        let changes = &mut inner.world.changes_before_offer;
        changes.push(Selection::Application(copied));
    }

    pub(super) fn clear_before_next_offer(&self) {
        let mut inner = self.lock();
        inner.world.changes_before_offer.push(Selection::Empty);
    }

    pub(super) fn copy_after_next_offer(&self, copied: Copied) {
        let mut inner = self.lock();
        let changes = &mut inner.world.changes_after_offer;
        changes.push(Selection::Application(copied));
    }

    pub(super) fn clear_after_next_offer(&self) {
        let mut inner = self.lock();
        inner.world.changes_after_offer.push(Selection::Empty);
    }

    pub(super) fn delay_next_offer(&self, delay: Duration) {
        self.lock().world.offer_delay = Some(delay);
    }

    /// Wait until a client has made the offer that is delayed.
    pub(super) fn wait_for_delayed_offer(&self) {
        let deadline = Instant::now() + WAIT;
        while self.lock().world.delayed_offer.is_none() {
            assert!(Instant::now() < deadline, "no client made an offer");
            sleep(Duration::from_millis(1));
        }
    }

    pub(super) fn stick_owner(&self) {
        self.lock().world.owner_is_stuck = true;
    }

    pub(super) fn stick_owner_for(&self, mime_type: &str) {
        self.lock().world.stuck_mime_type = Some(mime_type.to_string());
    }

    /// GTK 3 does this for SAVE_TARGETS.
    pub(super) fn block_owner_at(&self, mime_type: &str) {
        self.lock().world.blocking_mime_type = Some(mime_type.to_string());
    }

    /// The protocol does not promise an order.
    pub(super) fn reverse_names(&self) {
        self.lock().world.names_are_reversed = true;
    }

    /// Stop answering clients.
    pub(super) fn freeze(&self) {
        self.lock().frozen = true;
    }

    pub(super) fn thaw(&self) {
        self.lock().frozen = false;
    }

    /// The seat goes away.
    pub(super) fn finish_devices(&self) {
        for device in &self.lock().world.devices {
            match device {
                Device::Ext(device) => device.finished(),
                Device::Wlr(device) => device.finished(),
            }
        }
    }

    /// How often the clipboard has changed.
    pub(super) fn copies(&self) -> u64 {
        self.lock().world.copies
    }

    /// How often the clipboard became empty because its owner withdrew or left.
    pub(super) fn withdrawals(&self) -> u64 {
        self.lock().world.withdrawals
    }

    /// The formats on the clipboard now.
    pub(super) fn mime_types(&self) -> Vec<String> {
        self.lock().world.mime_types()
    }

    pub(super) fn bound(&self) -> Vec<&'static str> {
        self.lock().world.bound.clone()
    }

    /// The formats that clients asked for.
    pub(super) fn received(&self) -> Vec<String> {
        self.lock().world.received.clone()
    }

    /// The offers that clients have not destroyed.
    pub(super) fn live_offers(&self) -> usize {
        self.lock().world.live_offers
    }

    /// An application asks for the client's data, even for a format that the client
    /// does not offer. Returns the end to read.
    pub(super) fn request(&self, mime_type: &str) -> File {
        match &self.lock().world.selection {
            Selection::Client(source) => ask(source, mime_type),
            _ => panic!("no client owns the clipboard"),
        }
    }

    /// The same, unless no client offers the format now.
    pub(super) fn request_if_offered(&self, mime_type: &str) -> Option<File> {
        let world = &self.lock().world;
        match &world.selection {
            Selection::Client(source)
                if world
                    .source_mime_types(source)
                    .iter()
                    .any(|name| name == mime_type) =>
            {
                Some(ask(source, mime_type))
            }
            _ => None,
        }
    }

    /// What another application has on the clipboard in this format.
    pub(super) fn copied_bytes(&self, mime_type: &str) -> Option<Vec<u8>> {
        match &self.lock().world.selection {
            Selection::Application(copied) => {
                let mut formats = copied.iter();
                let (_, bytes) = formats.find(|(name, _)| name == mime_type)?;
                Some(bytes.clone())
            }
            _ => None,
        }
    }

    /// Wait until the clipboard holds these formats, in this order.
    pub(super) fn wait_for_mime_types(&self, expected: &[&str]) {
        let deadline = Instant::now() + WAIT;
        while self.mime_types() != expected {
            assert!(Instant::now() < deadline, "got {:?}", self.mime_types());
            sleep(Duration::from_millis(1));
        }
    }
}

impl GlobalDispatch<WlSeat, ()> for World {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<WlSeat>,
        _: &(),
        data_init: &mut DataInit<'_, Self>,
    ) {
        data_init.init(resource, ());
    }
}

impl Dispatch<WlSeat, ()> for World {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &WlSeat,
        _: wl_seat::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
    }
}

macro_rules! serve_data_control {
    ($variant:ident, $manager:ty, $manager_mod:path, $device:ty, $device_mod:path, $source:ty,
     $source_mod:path, $offer:ty, $offer_mod:path) => {
        const _: () = {
            use $device_mod as device;
            use $manager_mod as manager;
            use $offer_mod as offer;
            use $source_mod as source;

            impl GlobalDispatch<$manager, ()> for World {
                fn bind(
                    world: &mut Self,
                    _: &DisplayHandle,
                    _: &Client,
                    resource: New<$manager>,
                    _: &(),
                    data_init: &mut DataInit<'_, Self>,
                ) {
                    data_init.init(resource, ());
                    world.bound.push(stringify!($variant));
                }
            }

            impl Dispatch<$manager, ()> for World {
                fn request(
                    world: &mut Self,
                    client: &Client,
                    _: &$manager,
                    request: manager::Request,
                    _: &(),
                    dh: &DisplayHandle,
                    data_init: &mut DataInit<'_, Self>,
                ) {
                    match request {
                        manager::Request::CreateDataSource { id } => {
                            let source = data_init.init(id, ());
                            world.sources.push((source.id(), Vec::new()));
                        }
                        manager::Request::GetDataDevice { id, .. } => {
                            let device = data_init.init(id, ());
                            world.devices.push(Device::$variant(device.clone()));
                            world.announce(world.devices.len() - 1, dh);
                            // The wlr protocol has it since version 2.
                            if stringify!($variant) == "Ext" || device.version() >= 2 {
                                let offer = client
                                    .create_resource::<$offer, _, World>(dh, 1, None::<u64>)
                                    .unwrap();
                                device.data_offer(&offer);
                                offer.offer(PRIMARY.to_string());
                                device.primary_selection(Some(&offer));
                                world.live_offers += 1;
                            }
                        }
                        _ => {}
                    }
                }
            }

            impl Dispatch<$device, ()> for World {
                fn request(
                    world: &mut Self,
                    _: &Client,
                    _: &$device,
                    request: device::Request,
                    _: &(),
                    dh: &DisplayHandle,
                    _: &mut DataInit<'_, Self>,
                ) {
                    match request {
                        device::Request::SetSelection { source } => {
                            world.offer(source.map(Source::$variant), dh);
                        }
                        device::Request::SetPrimarySelection { .. } => {
                            panic!("a client changed the primary selection")
                        }
                        _ => {}
                    }
                }

                fn destroyed(world: &mut Self, _: ClientId, gone: &$device, _: &()) {
                    world.devices.retain(
                        |device| !matches!(device, Device::$variant(device) if device == gone),
                    );
                }
            }

            impl Dispatch<$source, ()> for World {
                fn request(
                    world: &mut Self,
                    _: &Client,
                    source: &$source,
                    request: source::Request,
                    _: &(),
                    _: &DisplayHandle,
                    _: &mut DataInit<'_, Self>,
                ) {
                    if let source::Request::Offer { mime_type } = request {
                        let mut sources = world.sources.iter_mut();
                        let (_, mime_types) = sources.find(|(id, _)| *id == source.id()).unwrap();
                        mime_types.push(mime_type);
                    }
                }

                /// The clipboard is empty once the source that filled it is gone.
                fn destroyed(world: &mut Self, _: ClientId, source: &$source, _: &()) {
                    let is_gone = |delayed: &mut (Instant, Option<Source>)| {
                        delayed
                            .1
                            .as_ref()
                            .is_some_and(|next| next.id() == source.id())
                    };
                    world.delayed_offer.take_if(is_gone);
                    let owns = matches!(
                        &world.selection,
                        Selection::Client(owner) if owner.id() == source.id()
                    );
                    if owns {
                        world.selection = Selection::Empty;
                        world.withdrawals += 1;
                        // There is nobody left to tell once the display is gone.
                        if let Some(handle) = source.handle().upgrade() {
                            world.announce_change(&handle.into());
                        }
                    }
                }
            }

            /// The data says which copy was offered. None is the primary selection.
            impl Dispatch<$offer, Option<u64>> for World {
                fn request(
                    world: &mut Self,
                    _: &Client,
                    _: &$offer,
                    request: offer::Request,
                    copy: &Option<u64>,
                    dh: &DisplayHandle,
                    _: &mut DataInit<'_, Self>,
                ) {
                    if let offer::Request::Receive { mime_type, fd } = request {
                        let copy = copy.expect("a client read the primary selection");
                        // The old offer gets nothing, so its reader sees the end.
                        if copy == world.copies {
                            world.receive(&mime_type, fd, dh);
                        }
                    }
                }

                fn destroyed(world: &mut Self, _: ClientId, _: &$offer, _: &Option<u64>) {
                    world.live_offers -= 1;
                }
            }
        };
    };
}

serve_data_control!(
    Ext,
    ExtManager,
    ext::ext_data_control_manager_v1,
    ExtDevice,
    ext::ext_data_control_device_v1,
    ExtSource,
    ext::ext_data_control_source_v1,
    ExtOffer,
    ext::ext_data_control_offer_v1
);
serve_data_control!(
    Wlr,
    WlrManager,
    wlr::zwlr_data_control_manager_v1,
    WlrDevice,
    wlr::zwlr_data_control_device_v1,
    WlrSource,
    wlr::zwlr_data_control_source_v1,
    WlrOffer,
    wlr::zwlr_data_control_offer_v1
);
