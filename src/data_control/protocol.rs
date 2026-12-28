//! `ext-data-control-v1` and `wlr-data-control-unstable-v1` behind one set of
//! types. They have the same requests and events under different names.

use super::State;
use std::os::fd::BorrowedFd;
use wayland_client::{
    backend::ObjectId,
    event_created_child,
    protocol::{wl_callback, wl_registry, wl_seat::WlSeat},
    Connection, Dispatch, Proxy, QueueHandle,
};
use wayland_protocols::ext::data_control::v1::client as ext;
use wayland_protocols_wlr::data_control::v1::client as wlr;

use ext::ext_data_control_device_v1::ExtDataControlDeviceV1 as ExtDevice;
use ext::ext_data_control_manager_v1::ExtDataControlManagerV1 as ExtManager;
use ext::ext_data_control_offer_v1::ExtDataControlOfferV1 as ExtOffer;
use ext::ext_data_control_source_v1::ExtDataControlSourceV1 as ExtSource;
use wlr::zwlr_data_control_device_v1::ZwlrDataControlDeviceV1 as WlrDevice;
use wlr::zwlr_data_control_manager_v1::ZwlrDataControlManagerV1 as WlrManager;
use wlr::zwlr_data_control_offer_v1::ZwlrDataControlOfferV1 as WlrOffer;
use wlr::zwlr_data_control_source_v1::ZwlrDataControlSourceV1 as WlrSource;

pub(super) enum Manager {
    Ext(ExtManager),
    Wlr(WlrManager),
}

pub(super) enum Device {
    Ext(ExtDevice),
    Wlr(WlrDevice),
}

pub(super) enum Source {
    Ext(ExtSource),
    Wlr(WlrSource),
}

pub(super) enum Offer {
    Ext(ExtOffer),
    Wlr(WlrOffer),
}

impl Manager {
    /// Bind the current protocol if the compositor has it, else the older one.
    pub(super) fn bind(
        registry: &wl_registry::WlRegistry,
        state: &State,
        qh: &QueueHandle<State>,
    ) -> Option<Self> {
        if let Some(name) = state.global(ExtManager::interface().name) {
            return Some(Self::Ext(registry.bind(name, 1, qh, ())));
        }
        let name = state.global(WlrManager::interface().name)?;
        // Version 2 only adds the primary selection, which this module leaves alone.
        Some(Self::Wlr(registry.bind(name, 1, qh, ())))
    }

    pub(super) fn device(&self, seat: &WlSeat, qh: &QueueHandle<State>) -> Device {
        match self {
            Self::Ext(manager) => Device::Ext(manager.get_data_device(seat, qh, ())),
            Self::Wlr(manager) => Device::Wlr(manager.get_data_device(seat, qh, ())),
        }
    }

    pub(super) fn source<'a>(
        &self,
        mime_types: impl Iterator<Item = &'a str>,
        qh: &QueueHandle<State>,
    ) -> Source {
        match self {
            Self::Ext(manager) => {
                let source = manager.create_data_source(qh, ());
                mime_types.for_each(|mime_type| source.offer(mime_type.to_string()));
                Source::Ext(source)
            }
            Self::Wlr(manager) => {
                let source = manager.create_data_source(qh, ());
                mime_types.for_each(|mime_type| source.offer(mime_type.to_string()));
                Source::Wlr(source)
            }
        }
    }
}

impl Device {
    pub(super) fn set_selection(&self, source: &Source) {
        match (self, source) {
            (Self::Ext(device), Source::Ext(source)) => device.set_selection(Some(source)),
            (Self::Wlr(device), Source::Wlr(source)) => device.set_selection(Some(source)),
            _ => unreachable!("one manager creates both the device and the source"),
        }
    }
}

impl Source {
    pub(super) fn destroy(&self) {
        match self {
            Self::Ext(source) => source.destroy(),
            Self::Wlr(source) => source.destroy(),
        }
    }
}

impl Offer {
    pub(super) fn id(&self) -> ObjectId {
        match self {
            Self::Ext(offer) => offer.id(),
            Self::Wlr(offer) => offer.id(),
        }
    }

    pub(super) fn receive(&self, mime_type: &str, pipe: BorrowedFd<'_>) {
        match self {
            Self::Ext(offer) => offer.receive(mime_type.to_string(), pipe),
            Self::Wlr(offer) => offer.receive(mime_type.to_string(), pipe),
        }
    }

    pub(super) fn destroy(&self) {
        match self {
            Self::Ext(offer) => offer.destroy(),
            Self::Wlr(offer) => offer.destroy(),
        }
    }
}

macro_rules! dispatch_data_control {
    ($variant:ident, $manager:ty, $device:ty, $device_mod:path, $source:ty, $source_mod:path,
     $offer:ty, $offer_mod:path) => {
        const _: () = {
            use $device_mod as device;
            use $offer_mod as offer;
            use $source_mod as source;

            impl Dispatch<$manager, ()> for State {
                fn event(
                    _: &mut Self,
                    _: &$manager,
                    _: <$manager as Proxy>::Event,
                    _: &(),
                    _: &Connection,
                    _: &QueueHandle<Self>,
                ) {
                }
            }

            impl Dispatch<$device, ()> for State {
                fn event(
                    state: &mut Self,
                    _: &$device,
                    event: device::Event,
                    _: &(),
                    _: &Connection,
                    _: &QueueHandle<Self>,
                ) {
                    match event {
                        device::Event::DataOffer { id } => state.introduce(id.id()),
                        device::Event::Selection { id } => state.select(id.map(Offer::$variant)),
                        device::Event::PrimarySelection { id } => {
                            state.discard(id.map(Offer::$variant))
                        }
                        device::Event::Finished => state.finished = true,
                        _ => {}
                    }
                }

                event_created_child!(State, $device, [
                    device::EVT_DATA_OFFER_OPCODE => ($offer, ())
                ]);
            }

            impl Dispatch<$offer, ()> for State {
                fn event(
                    state: &mut Self,
                    offer: &$offer,
                    event: offer::Event,
                    _: &(),
                    _: &Connection,
                    _: &QueueHandle<Self>,
                ) {
                    if let offer::Event::Offer { mime_type } = event {
                        state.add_mime_type(&offer.id(), mime_type);
                    }
                }
            }

            impl Dispatch<$source, ()> for State {
                fn event(
                    state: &mut Self,
                    _: &$source,
                    event: source::Event,
                    _: &(),
                    _: &Connection,
                    _: &QueueHandle<Self>,
                ) {
                    match event {
                        source::Event::Send { mime_type, fd } => {
                            state.requests.push((mime_type, fd))
                        }
                        source::Event::Cancelled => state.cancelled = Some(state.copies),
                        _ => {}
                    }
                }
            }
        };
    };
}

dispatch_data_control!(
    Ext,
    ExtManager,
    ExtDevice,
    ext::ext_data_control_device_v1,
    ExtSource,
    ext::ext_data_control_source_v1,
    ExtOffer,
    ext::ext_data_control_offer_v1
);
dispatch_data_control!(
    Wlr,
    WlrManager,
    WlrDevice,
    wlr::zwlr_data_control_device_v1,
    WlrSource,
    wlr::zwlr_data_control_source_v1,
    WlrOffer,
    wlr::zwlr_data_control_offer_v1
);

impl Dispatch<wl_registry::WlRegistry, ()> for State {
    fn event(
        state: &mut Self,
        _: &wl_registry::WlRegistry,
        event: wl_registry::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wl_registry::Event::Global {
            name, interface, ..
        } = event
        {
            state.globals.push((name, interface));
        }
    }
}

impl Dispatch<WlSeat, ()> for State {
    fn event(
        _: &mut Self,
        _: &WlSeat,
        _: <WlSeat as Proxy>::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

/// The number is the roundtrip's own, counted from 1.
impl Dispatch<wl_callback::WlCallback, u64> for State {
    fn event(
        state: &mut Self,
        _: &wl_callback::WlCallback,
        event: wl_callback::Event,
        number: &u64,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if matches!(event, wl_callback::Event::Done { .. }) {
            state.end_roundtrip(*number);
        }
    }
}
