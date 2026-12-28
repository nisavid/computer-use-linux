//! A call that the KDE portal backend itself answers.
//!
//! xdg-desktop-portal answers a key event once it has passed it on, so its reply
//! does not show that a frozen backend has handled the event. The backend
//! handles the calls that reach it in order, on one thread. So its answer to a
//! later call shows that it has handled every event that was answered before.
//!
//! This uses an interface that is internal to the portal. It shows nothing
//! about KWin, which gets the events from the backend. If another backend serves
//! the session while this one also runs, neither its answers nor its exit show
//! anything about the keys. So a new session is tied to this one only if it does
//! not say itself that it lacks the session.

use anyhow::{Context, Result};
use std::time::Duration;
use zbus::{
    fdo::DBusProxy,
    message::{Flags, Type},
    names::{BusName, OwnedUniqueName},
    Connection, Message, MessageStream, OwnedObjectPath,
};

pub(super) const SERVICE: &str = "org.freedesktop.impl.portal.desktop.kde";
const PATH: &str = "/org/freedesktop/portal/desktop";
const INTERFACE: &str = "org.freedesktop.impl.portal.RemoteDesktop";
const SESSION_INTERFACE: &str = "org.freedesktop.impl.portal.Session";
/// A healthy backend answers within milliseconds, also on a loaded host.
const ANSWER_TIMEOUT: Duration = Duration::from_millis(500);

/// The backend process that owned the KDE name when it was found. A later owner
/// of the name knows nothing about the sessions of this one.
#[derive(Clone)]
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
    /// The backend has left the bus, and KWin has released its keys. That does
    /// not hold for a mouse button: a window can miss its release.
    Gone,
    /// No usable answer in time, or the bus could not say whether it has left.
    Missing,
}

impl KdeBackend {
    /// The running backend, or `None` if the bus says that there is none.
    pub(super) async fn find(bus: &Connection) -> Result<Option<Self>> {
        let owner = owner(bus, BusName::try_from(SERVICE)?)
            .await
            .context("could not find out whether the KDE portal backend runs")?;
        let bus = bus.clone();
        Ok(owner.map(|owner| Self { bus, owner }))
    }

    /// Ask the backend for a property, to learn what it has handled.
    pub(super) async fn read(&self) -> Answer {
        let answer = tokio::time::timeout(ANSWER_TIMEOUT, self.answer()).await;
        match answer {
            Ok(Ok(Some(answer))) => answer,
            _ => match owner(&self.bus, self.owner.inner().into()).await {
                Ok(None) => Answer::Gone,
                _ => Answer::Missing,
            },
        }
    }

    /// Whether the backend itself says that it has no object for `session`. It
    /// makes one before `Start` and keeps it until the session closes. So right
    /// after `Start`, another backend serves the session, the session has already
    /// closed, or the backend that served it has left and this is a new one. The
    /// error comes from Qt. No answer in time, or any other one, shows nothing.
    pub(super) async fn lacks_session(&self, session: &OwnedObjectPath) -> bool {
        let reply = self.get(session.as_str(), SESSION_INTERFACE, "version");
        match tokio::time::timeout(ANSWER_TIMEOUT, reply).await {
            Ok(Ok(Some(reply))) => {
                let header = reply.header();
                let error = header.error_name().map(|name| name.as_str());
                error == Some("org.freedesktop.DBus.Error.UnknownObject")
            }
            _ => false,
        }
    }

    /// Whether the bus says that the backend is still connected.
    pub(super) async fn is_on_bus(&self) -> bool {
        matches!(
            owner(&self.bus, self.owner.inner().into()).await,
            Ok(Some(_))
        )
    }

    async fn answer(&self) -> zbus::Result<Option<Answer>> {
        let reply = self.get(PATH, INTERFACE, "AvailableDeviceTypes").await?;
        Ok(reply.and_then(|reply| {
            let header = reply.header();
            let error = header.error_name().map(|name| name.as_str());
            match (reply.message_type(), error) {
                (Type::MethodReturn, _) => Some(Answer::Handled),
                // Qt sends this one from the thread that handles the events. It
                // can send others without waiting for that thread.
                (_, Some("org.freedesktop.DBus.Error.UnknownProperty")) => Some(Answer::Handled),
                (_, Some("org.freedesktop.DBus.Error.UnknownInterface")) => Some(Answer::Never),
                _ => None,
            }
        }))
    }

    /// The backend's own reply when asked for a property. This sends its own
    /// message, so that no property cache can answer.
    async fn get(
        &self,
        path: &str,
        interface: &str,
        property: &str,
    ) -> zbus::Result<Option<Message>> {
        let call = Message::method_call(path, "Get")
            .destination(self.owner.as_str())
            .interface("org.freedesktop.DBus.Properties")
            .with_flags(Flags::NO_AUTO_START)
            .build(&(interface, property))?;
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
            let own = header.sender() == Some(self.owner.inner());
            drop(header);
            return Ok(own.then_some(message));
        }
        Ok(None)
    }
}

/// The owner of `name`, or `None` if the bus says that it has none.
async fn owner(bus: &Connection, name: BusName<'_>) -> Result<Option<OwnedUniqueName>> {
    let owner = async { DBusProxy::new(bus).await?.get_name_owner(name).await };
    match tokio::time::timeout(ANSWER_TIMEOUT, owner).await? {
        Err(zbus::fdo::Error::NameHasNoOwner(_)) => Ok(None),
        owner => Ok(Some(owner?)),
    }
}
