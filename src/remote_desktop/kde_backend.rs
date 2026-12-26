//! A call that the KDE portal backend itself answers.
//!
//! xdg-desktop-portal answers a key event once it has passed it on, so its reply
//! does not show that a frozen backend has handled the event. The backend
//! handles the calls that reach it in order, on one thread. So its answer to a
//! later call shows that it has handled every event that was answered before.
//!
//! This uses an interface that is internal to the portal. It shows nothing
//! about KWin, which gets the events from the backend.

use std::time::Duration;
use zbus::{
    fdo::DBusProxy,
    message::{Flags, Type},
    names::{BusName, OwnedUniqueName},
    Connection, Message, MessageStream,
};

const SERVICE: &str = "org.freedesktop.impl.portal.desktop.kde";
const INTERFACE: &str = "org.freedesktop.impl.portal.RemoteDesktop";
/// A healthy backend answers within milliseconds, also on a loaded host.
const ANSWER_TIMEOUT: Duration = Duration::from_millis(500);

/// The backend process that owned the KDE name when it was found.
pub(super) struct KdeBackend {
    bus: Connection,
    owner: OwnedUniqueName,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Answer {
    /// The backend has handled every call that reached it before this one.
    Handled,
    /// The backend answers, but not in a way that shows that.
    Never,
    /// The backend has left the bus, and KWin has released its keys.
    Gone,
    /// No usable answer in time.
    Missing,
}

impl KdeBackend {
    /// The running backend. `None` on other desktops.
    pub(super) async fn find(bus: &Connection) -> Option<Self> {
        let owner = owner(bus).await?;
        let bus = bus.clone();
        Some(Self { bus, owner })
    }

    /// Ask the backend for a property. This sends its own message, so that no
    /// property cache can answer.
    pub(super) async fn read(&self) -> Answer {
        let answer = tokio::time::timeout(ANSWER_TIMEOUT, self.answer()).await;
        match answer {
            Ok(Ok(Some(answer))) => answer,
            _ if owner(&self.bus).await.as_ref() != Some(&self.owner) => Answer::Gone,
            _ => Answer::Missing,
        }
    }

    async fn answer(&self) -> zbus::Result<Option<Answer>> {
        let call = Message::method_call("/org/freedesktop/portal/desktop", "Get")
            .destination(self.owner.as_str())
            .interface("org.freedesktop.DBus.Properties")
            .with_flags(Flags::NO_AUTO_START)
            .build(&(INTERFACE, "AvailableDeviceTypes"))?;
        let serial = call.primary_header().serial_num();
        let mut messages = MessageStream::from(&self.bus);
        self.bus.send(&call).await?;
        while let Some(message) = futures_util::StreamExt::next(&mut messages).await {
            let message = message?;
            let header = message.header();
            if header.reply_serial() != Some(serial) {
                continue;
            }
            // The bus can answer for the backend, which shows nothing.
            if header.sender() != Some(self.owner.inner()) {
                return Ok(None);
            }
            let error = header.error_name().map(|name| name.as_str());
            return Ok(match (message.message_type(), error) {
                (Type::MethodReturn, _) => Some(Answer::Handled),
                // Qt sends this one from the thread that handles the events. It
                // can send others without waiting for that thread.
                (_, Some("org.freedesktop.DBus.Error.UnknownProperty")) => Some(Answer::Handled),
                (_, Some("org.freedesktop.DBus.Error.UnknownInterface")) => Some(Answer::Never),
                _ => None,
            });
        }
        Ok(None)
    }
}

async fn owner(bus: &Connection) -> Option<OwnedUniqueName> {
    let name = BusName::try_from(SERVICE).ok()?;
    let owner = async { DBusProxy::new(bus).await?.get_name_owner(name).await };
    let owner = tokio::time::timeout(ANSWER_TIMEOUT, owner).await;
    owner.ok()?.ok()
}
