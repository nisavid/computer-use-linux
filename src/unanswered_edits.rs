//! Accessibility edits that their application has not answered.
//!
//! The application may still apply such an edit, over a later one. It may also be
//! at work on it: an action that opens a dialog can stay unanswered until the
//! dialog closes. So before the next edit the application gets one read. If it
//! answers, the edit is sent, and the reply says that an earlier one is
//! still unconfirmed, unless that one has been answered by then. If the
//! read gets no answer, the edit is refused.
//!
//! This assumes that an application handles its messages in order: it cannot
//! answer the read before it has started the earlier edit. An application that
//! handles them out of order could still apply that edit later. The read uses
//! another connection than that edit, so the bus must also deliver the two in the
//! order they were sent.
//! An application that registers again on a new accessibility bus counts as
//! another one.
//!
//! The call itself writes its edit. If it ends before the whole message is
//! written, the rest is dropped and the connection, which is the edit's own, is
//! closed. The bus delivers only whole messages, so the application never gets
//! that edit. Once the message is written, a task of its own waits for the answer,
//! and goes on listening after the call has ended.
//!
//! Keyboard and pointer input is never refused, because it may be what recovers
//! the application. Its reply gets a warning if the call named a window or an
//! element of that application. Nothing is looked up to find that out.

use crate::{
    atspi_transport::BoundedConnection,
    input_gate::{CallScope, Dispatch, Stopped, CHANGE_MAY_STILL_APPLY},
};
use anyhow::{anyhow, bail, Context, Result};
use std::{
    collections::HashSet,
    future::{poll_fn, Future},
    sync::{Arc, Mutex, Weak},
    task::Poll,
    time::Duration,
};
use tokio::time::{timeout_at, Instant};
use zbus::{fdo, names::BusName, OwnedGuid};

const REFUSAL: &str = "An earlier accessibility edit to this application has not been answered and may still be applied, so it could overwrite this one. Accessibility edits to the application are refused until it answers or leaves the accessibility bus; keyboard and pointer input is not.";
const UNCONFIRMED: &str =
    "An earlier accessibility edit to this application is still unconfirmed. It may have opened a dialog.";
const WARNING: &str =
    "Warning: an earlier accessibility edit to this application is unanswered and may still be applied.";
/// How long the application has to answer the read before the next edit. The
/// question to the bus after an error has the same deadline.
const READ_TIMEOUT: Duration = Duration::from_secs(1);

/// An edit that was sent. Its task holds it until the answer comes, or until
/// none can come.
struct Edit {
    /// The application's unique name on the accessibility bus.
    app: String,
    /// Its process, where the call had already looked it up.
    pid: Option<u32>,
}

#[derive(Default)]
struct Records {
    waiting: Vec<Weak<Edit>>,
    /// Applications with an edit whose answer cannot come any more, and their
    /// bus. A bus never reuses a unique name, but another bus can have the same
    /// one. Process ids are not kept, because another process could get the
    /// same one after the application has left. A record ends with the first
    /// successful read, or when the bus says that the application has left.
    given_up: HashSet<(String, OwnedGuid)>,
}

impl Records {
    fn waiting(&self, matches: impl Fn(&Edit) -> bool) -> bool {
        let mut edits = self.waiting.iter().filter_map(Weak::upgrade);
        edits.any(|edit| matches(&edit))
    }

    fn owes(&self, app: &str) -> bool {
        // By name alone: a record from another bus can only add a read or a warning.
        self.given_up.iter().any(|(name, _)| name == app) || self.waiting(|edit| edit.app == app)
    }

    fn add(&mut self, edit: &Arc<Edit>) {
        self.waiting.retain(|edit| edit.strong_count() > 0);
        self.waiting.push(Arc::downgrade(edit));
    }
}

/// The unanswered edits of one server.
#[derive(Clone, Default)]
pub(crate) struct UnansweredEdits(Arc<Mutex<Records>>);

/// One call's view of its server's unanswered edits. Clones share it.
#[derive(Clone, Default)]
pub(crate) struct CallEdits {
    unanswered: UnansweredEdits,
    /// The sentence that the call's reply gets.
    note: Arc<Mutex<Option<&'static str>>>,
}

/// The unique bus name in an element's object reference.
fn app_of(object_ref: &str) -> &str {
    object_ref.split('/').next().unwrap_or_default()
}

impl CallEdits {
    pub(crate) fn new(unanswered: UnansweredEdits) -> Self {
        Self {
            unanswered,
            note: Arc::default(),
        }
    }

    /// Whether the application must answer a read before it gets another edit.
    pub(crate) fn needs_read(&self, object_ref: &str) -> bool {
        *self.note.lock().unwrap() != Some(UNCONFIRMED)
            && self.unanswered.0.lock().unwrap().owes(app_of(object_ref))
    }

    /// Refuse another edit to an application that owes an answer and does not
    /// answer a read either. Check it under the input lock, before anything
    /// else is sent to the application. A call reads only once.
    pub(crate) async fn check(
        &self,
        scope: &CallScope,
        conn: &BoundedConnection,
        object_ref: &str,
    ) -> Result<()> {
        // The accessibility bus may have been replaced since.
        // `conn` was opened under the input lock, and the address lookup never goes
        // back to an older bus, so no record here is from a newer one.
        let same_bus = |(_, bus): &(String, OwnedGuid)| bus == conn.server_guid();
        self.unanswered.0.lock().unwrap().given_up.retain(same_bus);
        if !self.needs_read(object_ref) {
            return Ok(());
        }
        let app = app_of(object_ref);
        // Not `Peer.Ping`: a D-Bus library can answer that one by itself, while
        // the application hangs. GLib's D-Bus thread also reports a missing
        // object by itself (read from its source, not tested), so the read goes
        // to the object of the edit, which then gets the same error.
        let path = &object_ref[app.len()..];
        let accessible = Some("org.a11y.atspi.Accessible");
        let read = conn.call_method(Some(app), path, accessible, "GetRole", &());
        let deadline = Instant::now() + READ_TIMEOUT;
        let Ok(result) = scope.run(timeout_at(deadline, read)).await? else {
            return Err(Stopped::refused(REFUSAL).into());
        };
        // If the bus does not say so in time, the application has not left.
        let left = result.is_err() && {
            let answer = scope.run(timeout_at(deadline, has_left(conn, app))).await?;
            matches!(answer, Ok(Ok(true)))
        };
        if !left && !is_answer(&result, conn) {
            return Err(Stopped::refused(REFUSAL).into());
        }
        let mut records = self.unanswered.0.lock().unwrap();
        // The earlier edit may have been answered since. This is best effort: its
        // answer comes on another connection, so if it arrives together with the
        // read's, its task may not have dropped the record yet. If the
        // application has left, this edit fails as it would without the record.
        if !left && records.owes(app) {
            *self.note.lock().unwrap() = Some(UNCONFIRMED);
        }
        // Any other error lets this edit go, but does not end the record.
        if left || result.is_ok() {
            let record = (app.to_string(), conn.server_guid().clone());
            records.given_up.remove(&record);
        }
        Ok(())
    }

    /// Record that keyboard or pointer input is for this element.
    pub(crate) fn name_element(&self, object_ref: &str) {
        self.name(|records| records.owes(app_of(object_ref)));
    }

    /// Record that keyboard or pointer input is for a window of this process.
    pub(crate) fn name_window(&self, pid: Option<u32>) {
        self.name(|records| records.waiting(|edit| pid.is_some() && edit.pid == pid));
    }

    fn name(&self, owes: impl Fn(&Records) -> bool) {
        if owes(&self.unanswered.0.lock().unwrap()) {
            self.note.lock().unwrap().get_or_insert(WARNING);
        }
    }

    /// The sentence for the call's reply.
    pub(crate) fn note(&self) -> Option<String> {
        self.note.lock().unwrap().map(str::to_string)
    }

    /// Leave an edit unanswered until the returned value drops.
    #[cfg(test)]
    pub(crate) fn hold(&self, object_ref: &str, pid: Option<u32>) -> impl Sized {
        let app = app_of(object_ref).to_string();
        let edit = Arc::new(Edit { app, pid });
        self.unanswered.0.lock().unwrap().add(&edit);
        edit
    }

    /// Send `change` to the application that owns `object_ref`, and wait for its
    /// answer until the call stops. If the call stops before the change is
    /// written whole, the application gets nothing, and `conn` is closed.
    /// `failure` says what failed.
    pub(crate) async fn send<T: Send + 'static>(
        &self,
        dispatch: &Dispatch,
        conn: &BoundedConnection,
        (object_ref, pid): (&str, Option<u32>),
        failure: String,
        change: impl Future<Output = zbus::Result<T>> + Send + 'static,
    ) -> Result<T> {
        if conn.is_broken() {
            bail!("{failure}: the accessibility connection was lost. No input was sent.");
        }
        let edit = Arc::new(Edit {
            app: app_of(object_ref).to_string(),
            pid,
        });
        let unanswered = self.unanswered.clone();
        unanswered.0.lock().unwrap().add(&edit);
        let conn = conn.clone();
        let mut change = Box::pin(change);
        // Nothing else makes a method call on this connection meanwhile, so one
        // more written call is the change.
        let before = conn.calls_written();
        let written = poll_fn(|context| match change.as_mut().poll(context) {
            Poll::Ready(result) => Poll::Ready(Some(result)),
            Poll::Pending if conn.calls_written() > before => Poll::Ready(None),
            Poll::Pending => Poll::Pending,
        });
        // This checks whether the call has ended before each poll.
        let result = match dispatch.scope().run(written).await {
            Ok(result) => result,
            Err(stopped) => {
                drop(change);
                conn.discard();
                return Err(stopped.into());
            }
        };
        // Dropping the handle leaves the task running.
        let task = tokio::spawn(async move {
            let result = match result {
                Some(result) => result,
                None => change.await,
            };
            let answered = is_answer(&result, &conn);
            if !answered {
                let mut records = unanswered.0.lock().unwrap();
                let bus = conn.server_guid().clone();
                records.given_up.insert((edit.app.clone(), bus));
            }
            drop(edit);
            (result, answered)
        });
        match dispatch.answer(task).await? {
            Ok((result, true)) => result.context(failure),
            Ok((result, false)) => result.with_context(|| no_answer(&failure)),
            Err(error) => Err(anyhow!(error).context(no_answer(&failure))),
        }
    }
}

fn no_answer(failure: &str) -> String {
    format!("{failure}: no answer came from the application. {CHANGE_MAY_STILL_APPLY}")
}

/// Whether the application answered, rather than the bus or a lost connection.
/// The bus says `NoReply` when the application leaves, and also when the bus's
/// own time limit for an answer ends (five minutes in at-spi2's configuration
/// for dbus-daemon). An answer that comes later is not delivered.
fn is_answer<T>(result: &zbus::Result<T>, conn: &BoundedConnection) -> bool {
    match result {
        Ok(_) | Err(zbus::Error::MethodError(..)) => true,
        Err(zbus::Error::FDO(error)) => !matches!(**error, fdo::Error::NoReply(_)),
        Err(zbus::Error::InputOutput(_)) => false,
        Err(_) => !conn.is_broken(),
    }
}

/// Whether the bus says that nothing has the unique name `app` any more. An
/// error does not show that: an application can send the same ones, and zbus does
/// not keep the sender of a standard error.
async fn has_left(conn: &BoundedConnection, app: &str) -> Result<bool> {
    let bus = fdo::DBusProxy::new(conn).await?;
    Ok(!bus.name_has_owner(BusName::try_from(app)?).await?)
}

#[cfg(test)]
mod tests;
