//! What reaches a slow, frozen, or lossy portal, and what the caller learns.

use super::{
    owner_tests::{keyboard, pointer, wait_until, TestBus, SESSION},
    *,
};
use crate::input_gate::{
    testing::{expire_in, permit, scope},
    CallScope, Permit, Stopped, Target,
};
use std::{collections::VecDeque, sync::Mutex, time::Instant};
use zbus::{
    message::{Flags, Type},
    Message, MessageStream,
};

const CONTROL: i32 = 0xffe3;
const V: i32 = 0x76;
const CLOSE: (i32, u32) = (0, 2);
const MOTION: (i32, u32) = (0, 10);
const SCROLL: (i32, u32) = (0, 11);

enum Answer {
    After(Duration),
    /// As xdg-desktop-portal answers once the session has ended.
    InvalidSession,
    Never,
}
use Answer::{After, InvalidSession, Never};
const NOW: Answer = After(Duration::ZERO);

type Events = Arc<Mutex<Vec<((i32, u32), Instant)>>>;

/// Records each key or button event, and the calls that the constants above name.
struct ScriptedPortal {
    _bus: TestBus,
    connection: PortalConnection,
    events: Events,
}

impl ScriptedPortal {
    async fn start(mut script: impl FnMut((i32, u32)) -> Answer + Send + 'static) -> Self {
        let bus = TestBus::start();
        let service = bus.connect().await;
        service.request_name(PORTAL_DESKTOP_SERVICE).await.unwrap();
        let events = Events::default();
        let received = Arc::clone(&events);
        let mut incoming = MessageStream::from(&service);
        tokio::spawn(async move {
            while let Some(Ok(message)) = incoming.next().await {
                if message.message_type() != Type::MethodCall {
                    continue;
                }
                let member = message.header().member().unwrap().to_string();
                let event = match member.as_str() {
                    "Close" => CLOSE,
                    "NotifyPointerMotionAbsolute" => MOTION,
                    "NotifyPointerAxisDiscrete" => SCROLL,
                    _ => {
                        type Body = (OwnedObjectPath, HashMap<String, OwnedVariant>, i32, u32);
                        let (_, _, code, state): Body = message.body().deserialize().unwrap();
                        (code, state)
                    }
                };
                received.lock().unwrap().push((event, Instant::now()));
                let answer = script(event);
                let service = service.clone();
                tokio::spawn(async move {
                    let header = message.header();
                    let reply = match answer {
                        Never => return,
                        InvalidSession => {
                            Message::error(&header, "org.freedesktop.DBus.Error.AccessDenied")
                                .build(&"Invalid session")
                        }
                        After(delay) => {
                            tokio::time::sleep(delay).await;
                            Message::method_return(&header).build(&())
                        }
                    };
                    service.send(&reply.unwrap()).await.unwrap();
                });
            }
        });
        let connection = PortalConnection::open(bus.connect().await, true);
        let connection = connection.await.unwrap();
        Self {
            _bus: bus,
            connection,
            events,
        }
    }

    fn events(&self) -> Vec<(i32, u32)> {
        let events = self.events.lock().unwrap();
        events.iter().map(|(event, _)| *event).collect()
    }

    /// When `event` first arrived.
    fn arrival(&self, event: (i32, u32)) -> Instant {
        let events = self.events.lock().unwrap();
        events.iter().find(|(seen, _)| *seen == event).unwrap().1
    }

    /// How long the key was down, if the portal applies events as they arrive.
    fn held(&self, key: i32) -> Duration {
        self.arrival((key, KEY_RELEASED)) - self.arrival((key, KEY_PRESSED))
    }

    /// Paste, let the cleanup finish, and return the error and the warning.
    async fn paste(&self) -> (Option<String>, Option<&'static str>) {
        let session = keyboard(&self.connection);
        assert_eq!(session.session_handle.as_str(), SESSION);
        let failure = chord(&session, permit()).await.err();
        session.wait_for_input_idle().await;
        let error = failure.map(|failure| format!("{:#}", failure.error));
        (error, session.release_warning())
    }
}

async fn chord(
    session: &PortalKeyboardSession,
    permit: Permit,
) -> std::result::Result<(), ChordError> {
    let modifiers = [PortalKey::Keysym(CONTROL)];
    press_key_chord(
        session,
        &modifiers,
        PortalKey::Keysym(V),
        true,
        permit,
        || {},
    )
    .await
}

const CONTROL_DOWN: (i32, u32) = (CONTROL, KEY_PRESSED);
const CONTROL_UP: (i32, u32) = (CONTROL, KEY_RELEASED);
const V_DOWN: (i32, u32) = (V, KEY_PRESSED);
const V_UP: (i32, u32) = (V, KEY_RELEASED);
const CHORD: [(i32, u32); 4] = [CONTROL_DOWN, V_DOWN, V_UP, CONTROL_UP];
const SLOW: Duration = Duration::from_millis(600);
const ONLY_MODIFIERS: &str = ". The shortcut was not sent, only its modifiers at most.";

/// Long enough for a loaded machine, and well under any key repeat delay that
/// the delayed replies would exceed.
const SHORT_HOLD: Duration = Duration::from_millis(400);

#[tokio::test]
async fn a_prompt_portal_gets_each_event_of_a_chord_once() {
    let portal = ScriptedPortal::start(|_| NOW).await;
    assert_eq!(portal.paste().await, (None, None));
    assert_eq!(portal.events(), CHORD);
}

#[tokio::test]
async fn a_slow_portal_does_not_hold_the_key_and_is_reported() {
    let portal = ScriptedPortal::start(|_| After(SLOW)).await;
    let (error, warning) = portal.paste().await;
    assert!(error.unwrap().contains("answered a key late"));
    assert_eq!(warning, None);
    // The first release of V can overtake its press in the portal, so another
    // follows once both have been answered. Everything else waits its turn.
    assert_eq!(
        portal.events(),
        [CONTROL_DOWN, V_DOWN, V_UP, V_UP, CONTROL_UP, CLOSE]
    );
    assert!(portal.held(V) < SHORT_HOLD, "{:?}", portal.held(V));
    assert!(portal.arrival(V_DOWN) - portal.arrival(CONTROL_DOWN) >= SLOW);
    let events = portal.events.lock().unwrap();
    assert!(events[3].1 - events[1].1 >= SLOW);
}

#[tokio::test]
async fn a_late_reply_counts_for_the_key_but_not_for_its_modifier() {
    for with_backend in [false, true] {
        for late in CHORD {
            let mut portal =
                ScriptedPortal::start(move |event| if event == late { After(SLOW) } else { NOW })
                    .await;
            if with_backend {
                Backend::start(&mut portal, [Reads::Value, Reads::Value]).await;
            }
            let session = keyboard(&portal.connection);
            let result = chord(&session, permit()).await;
            session.wait_for_input_idle().await;
            assert_eq!(session.release_warning(), None, "{late:?}");
            assert!(portal.held(V) < SHORT_HOLD);
            if late.0 == CONTROL {
                assert!(result.is_ok() && session.is_valid(), "{late:?}: {result:?}");
                assert_eq!(portal.events(), CHORD);
            } else {
                let error = result.unwrap_err().error.to_string();
                assert!(error.contains("answered a key late"), "{late:?}: {error}");
                assert!(!session.is_valid());
                assert_eq!(portal.events().last(), Some(&CLOSE), "{late:?}");
            }
        }
    }
}

#[tokio::test]
async fn a_late_reply_warns_when_the_close_gets_no_answer() {
    let portal = ScriptedPortal::start(|event| match event {
        CLOSE => Never,
        V_DOWN => After(SLOW),
        _ => NOW,
    })
    .await;
    let (error, warning) = portal.paste().await;
    assert!(error.is_some());
    assert_eq!(warning, Some(UNRELEASED_WARNING));
}

#[tokio::test]
async fn the_key_is_never_pressed_without_an_answer_for_its_modifier() {
    let portal = ScriptedPortal::start(|_| Never).await;
    let session = keyboard(&portal.connection);
    let failure = chord(&session, permit()).await.unwrap_err();
    assert!(failure.committed && !failure.key_sent);
    let message = failure.press_key_message();
    assert!(message.starts_with("The remote desktop portal did not confirm a modifier: "));
    assert!(message.contains("timed out"), "{message}");
    assert!(message.ends_with(ONLY_MODIFIERS), "{message}");
    assert_eq!(message.matches("not sent").count(), 1, "{message}");
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
    assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP, CLOSE]);
}

#[tokio::test]
async fn a_session_lost_after_a_modifier_says_that_the_key_was_not_sent() {
    let mut portal = ScriptedPortal::start(|event| match event {
        CONTROL_DOWN => After(SLOW),
        _ => NOW,
    })
    .await;
    let backend = Backend::start(&mut portal, [Reads::Value]).await;
    let session = keyboard(&portal.connection);
    let scope = scope();
    let modifiers = [PortalKey::Keysym(CONTROL)];
    let key = PortalKey::Keysym(V);
    let lose = async {
        wait_until(|| !portal.events().is_empty()).await;
        backend.exit().await;
    };
    let permit = key_permit(&scope);
    let press = press_key_chord(&session, &modifiers, key, false, permit, || {});
    let failure = tokio::join!(press, lose).0.unwrap_err();
    let message = failure.press_key_message();
    assert!(message.contains("no longer valid"), "{message}");
    assert!(message.ends_with(ONLY_MODIFIERS), "{message}");
    session.wait_for_input_idle().await;
    assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP]);
}

#[tokio::test]
async fn a_portal_that_freezes_on_the_key_still_gets_every_release() {
    let portal =
        ScriptedPortal::start(|event| if event == CONTROL_DOWN { NOW } else { Never }).await;
    let (error, warning) = portal.paste().await;
    assert!(error.unwrap().contains("timed out"));
    assert_eq!(warning, Some(UNRELEASED_WARNING));
    assert!(portal.held(V) < SHORT_HOLD);
    assert_eq!(
        portal.events(),
        [CONTROL_DOWN, V_DOWN, V_UP, V_UP, CONTROL_UP, CLOSE]
    );
}

#[tokio::test]
async fn a_lost_reply_warns_although_the_session_closed() {
    for lost in [V_DOWN, V_UP, CONTROL_UP] {
        // Only the first one is lost.
        let mut lost = Some(lost);
        let portal = ScriptedPortal::start(move |event| {
            if lost == Some(event) {
                lost = None;
                return Never;
            }
            NOW
        })
        .await;
        let (error, warning) = portal.paste().await;
        assert!(error.unwrap().contains("timed out"));
        assert_eq!(portal.events().last(), Some(&CLOSE));
        assert_eq!(warning, Some(UNRELEASED_WARNING));
    }
}

#[tokio::test]
async fn a_lost_modifier_release_warns_and_does_not_hold_up_the_others() {
    const SHIFT: i32 = 0xffe1;
    const SHIFT_UP: (i32, u32) = (SHIFT, KEY_RELEASED);
    let mut lost = true;
    let portal = ScriptedPortal::start(move |event| {
        if event == SHIFT_UP && std::mem::take(&mut lost) {
            return Never;
        }
        NOW
    })
    .await;
    let session = keyboard(&portal.connection);
    let modifiers = [CONTROL, SHIFT].map(PortalKey::Keysym);
    let key = PortalKey::Keysym(V);
    let failure = press_key_chord(&session, &modifiers, key, true, permit(), || {}).await;
    let error = format!("{:#}", failure.unwrap_err().error);
    assert!(error.contains("timed out"), "{error}");
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
    let shift_down = (SHIFT, KEY_PRESSED);
    assert_eq!(
        portal.events(),
        [
            CONTROL_DOWN,
            shift_down,
            V_DOWN,
            V_UP,
            SHIFT_UP,
            SHIFT_UP,
            CONTROL_UP,
            CLOSE
        ]
    );
}

#[tokio::test]
async fn a_press_refused_after_sharing_ended_gives_no_warning() {
    let portal = ScriptedPortal::start(|_| InvalidSession).await;
    let (error, warning) = portal.paste().await;
    assert!(error.unwrap().contains("Invalid session"));
    assert_eq!(warning, None);
    assert_eq!(portal.events(), [CONTROL_DOWN]);

    let session = keyboard(&portal.connection);
    let scope = scope();
    let text = scope.permit(scope.admit_text("a").unwrap(), Target::Unnamed);
    assert!(type_text_with_keysyms(&session, text).await.is_err());
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), None);
}

#[tokio::test]
async fn a_key_accepted_before_sharing_ended_keeps_the_warning() {
    let portal = ScriptedPortal::start(|event| {
        if event == CONTROL_DOWN {
            NOW
        } else {
            InvalidSession
        }
    })
    .await;
    let (error, warning) = portal.paste().await;
    assert!(error.unwrap().contains("Invalid session"));
    assert_eq!(warning, Some(UNRELEASED_WARNING));
}

/// A permit whose target check asks the bus, as a focus check does, and gives
/// these answers in turn.
fn checked_permit(scope: &CallScope, bus: &Connection, answers: &[Result<(), &str>]) -> Permit {
    let answers: VecDeque<Result<(), String>> = answers
        .iter()
        .map(|answer| answer.map_err(str::to_string))
        .collect();
    let (bus, answers) = (bus.clone(), Arc::new(Mutex::new(answers)));
    let check = move || {
        let (bus, answers) = (bus.clone(), Arc::clone(&answers));
        Box::pin(async move {
            let dbus = zbus::fdo::DBusProxy::new(&bus).await.unwrap();
            dbus.get_id().await.unwrap();
            let answer = answers.lock().unwrap().pop_front();
            answer.expect("one check too many")
        }) as futures_util::future::BoxFuture<'static, _>
    };
    scope.permit(scope.admit_action(), Target::Checked(Arc::new(check)))
}

#[tokio::test]
async fn a_paste_checks_its_target_again_before_the_key() {
    let portal = ScriptedPortal::start(|_| NOW).await;
    let session = keyboard(&portal.connection);
    let scope = scope();
    let answers = [Ok(()), Err("The window changed.")];
    let permit = checked_permit(&scope, &portal.connection.bus, &answers);
    let failure = chord(&session, permit).await.unwrap_err();
    assert!(failure.committed && !failure.key_sent);
    assert!(failure.error.is::<Stopped>());
    let message = failure.error.to_string();
    assert!(message.starts_with("The window changed. The shortcut was not sent"));
    session.wait_for_input_idle().await;
    assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP]);
    assert!(session.is_valid() && session.release_warning().is_none());
}

#[tokio::test]
async fn a_key_checks_its_target_again_only_after_a_late_modifier() {
    const CHANGED: Result<(), &str> = Err("The window changed.");
    for (delay, answers, sent) in [
        (SLOW, vec![Ok(()), CHANGED], false),
        (SLOW, vec![Ok(()), Ok(())], true),
        // A second check would panic here.
        (Duration::ZERO, vec![Ok(())], true),
    ] {
        let portal = ScriptedPortal::start(move |event| match event {
            CONTROL_DOWN => After(delay),
            _ => NOW,
        })
        .await;
        let session = keyboard(&portal.connection);
        let scope = scope();
        let permit = checked_permit(&scope, &portal.connection.bus, &answers);
        let modifiers = [PortalKey::Keysym(CONTROL)];
        let key = PortalKey::Keysym(V);
        let result = press_key_chord(&session, &modifiers, key, false, permit, || {}).await;
        session.wait_for_input_idle().await;
        assert!(session.is_valid() && session.release_warning().is_none());
        if sent {
            assert!(result.is_ok(), "{result:?}");
            assert_eq!(portal.events(), CHORD);
        } else {
            let failure = result.unwrap_err();
            assert!(!failure.key_sent && failure.error.is::<Stopped>());
            assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP]);
        }
    }
}

/// The focus can change during any other call, so none may come between.
#[tokio::test]
async fn nothing_is_sent_between_a_focus_answer_and_the_next_key() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let _backend = Backend::start(&mut portal, [Reads::Value, Reads::Value]).await;
    let session = keyboard(&portal.connection);
    let client = portal.connection.bus.clone();
    let name = client.unique_name().unwrap().to_string();
    let monitor = portal._bus.connect().await;
    let mut seen = MessageStream::from(&monitor);
    let monitoring = zbus::fdo::MonitoringProxy::new(&monitor).await.unwrap();
    monitoring.become_monitor(&[], 0).await.unwrap();

    let scope = scope();
    let permit = checked_permit(&scope, &client, &[Ok(()), Ok(())]);
    chord(&session, permit).await.unwrap();
    client.close().await.unwrap();

    let mut calls = Vec::new();
    let read = async {
        while calls.iter().filter(|call| *call == "Get").count() < 2 {
            let message = seen.next().await.unwrap().unwrap();
            let header = message.header();
            if header.sender().map(|sender| sender.as_str()) == Some(name.as_str()) {
                calls.extend(header.member().map(|member| member.to_string()));
            }
        }
    };
    tokio::time::timeout(Duration::from_secs(10), read)
        .await
        .unwrap();
    let first = calls.iter().position(|call| call == "Get").unwrap();
    let key = "NotifyKeyboardKeysym";
    assert_eq!(
        calls[first..],
        ["Get", "GetId", key, "GetId", key, key, key, "Get"]
    );
}

/// What the KDE portal backend answers to one read.
#[derive(Clone, Copy, Debug)]
enum Reads {
    Value,
    Error(&'static str),
    Nothing,
    /// It leaves the bus.
    Exit,
}
const KDE_BACKEND: &str = "org.freedesktop.impl.portal.desktop.kde";
const UNKNOWN_PROPERTY: Reads = Reads::Error("org.freedesktop.DBus.Error.UnknownProperty");
const UNKNOWN_INTERFACE: Reads = Reads::Error("org.freedesktop.DBus.Error.UnknownInterface");
const UNKNOWN_OBJECT: Reads = Reads::Error("org.freedesktop.DBus.Error.UnknownObject");

/// A session that is opened after `SESSION`. Every backend knows it.
const NEXT_SESSION: &str = "/org/freedesktop/portal/desktop/session/test/next";

struct Backend {
    service: Connection,
    unread: Arc<Mutex<VecDeque<Reads>>>,
    /// How often it was asked whether it has the session.
    asked: Arc<AtomicU64>,
}

impl Backend {
    /// Start a backend that serves the session, and tie the portal's connection
    /// to it as if the portal had just answered `Start`.
    async fn start(portal: &mut ScriptedPortal, reads: impl IntoIterator<Item = Reads>) -> Self {
        Self::start_with(portal, Reads::Value, reads).await
    }

    /// Like `start`, with this answer when asked for the session's object.
    async fn start_with(
        portal: &mut ScriptedPortal,
        session: Reads,
        reads: impl IntoIterator<Item = Reads>,
    ) -> Self {
        let backend = Self::run_with(&portal._bus, session, reads).await;
        bind(&mut portal.connection).await.unwrap();
        assert_eq!(backend.asked(), 1);
        backend
    }

    /// Start a backend, which replaces one that already runs.
    async fn run(bus: &TestBus, reads: impl IntoIterator<Item = Reads>) -> Self {
        Self::run_with(bus, Reads::Value, reads).await
    }

    async fn run_with(
        bus: &TestBus,
        session: Reads,
        reads: impl IntoIterator<Item = Reads>,
    ) -> Self {
        use zbus::fdo::RequestNameFlags;
        let service = bus.connect().await;
        let flags = RequestNameFlags::ALLOW_REPLACEMENT
            | RequestNameFlags::REPLACE_EXISTING
            | RequestNameFlags::DO_NOT_QUEUE;
        service
            .request_name_with_flags(KDE_BACKEND, flags)
            .await
            .unwrap();
        let unread = Arc::new(Mutex::new(reads.into_iter().collect::<VecDeque<_>>()));
        let answers = Arc::clone(&unread);
        let asked = Arc::new(AtomicU64::new(0));
        let questions = Arc::clone(&asked);
        let mut incoming = MessageStream::from(&service);
        let replies = service.clone();
        tokio::spawn(async move {
            while let Some(Ok(message)) = incoming.next().await {
                if message.message_type() != Type::MethodCall {
                    continue;
                }
                let header = message.header();
                // Nothing may start a backend, or reach a later owner of the name.
                assert!(header.primary().flags().contains(Flags::NO_AUTO_START));
                let name = replies.unique_name().unwrap().as_str();
                assert_eq!(header.destination().unwrap().as_str(), name);
                let body = message.body();
                let (interface, property): (&str, &str) = body.deserialize().unwrap();
                let path = header.path().unwrap().as_str();
                let answer = if path == SESSION || path == NEXT_SESSION {
                    assert_eq!(interface, "org.freedesktop.impl.portal.Session");
                    assert_eq!(property, "version");
                    questions.fetch_add(1, Ordering::Relaxed);
                    match path {
                        SESSION => session,
                        _ => Reads::Value,
                    }
                } else {
                    assert_eq!(interface, "org.freedesktop.impl.portal.RemoteDesktop");
                    assert_eq!(property, "AvailableDeviceTypes");
                    let answer = answers.lock().unwrap().pop_front();
                    answer.expect("one read too many")
                };
                let reply = match answer {
                    Reads::Value => Message::method_return(&header).build(&Variant::from(3u32)),
                    Reads::Error(name) => Message::error(&header, name).build(&"no"),
                    Reads::Nothing => continue,
                    Reads::Exit => return replies.close().await.unwrap(),
                };
                replies.send(&reply.unwrap()).await.unwrap();
            }
        });
        Self {
            service,
            unread,
            asked,
        }
    }

    async fn exit(self) {
        self.service.close().await.unwrap();
    }

    fn unread(&self) -> usize {
        self.unread.lock().unwrap().len()
    }

    fn asked(&self) -> u64 {
        self.asked.load(Ordering::Relaxed)
    }
}

/// Bind the test's session, as once the portal has answered its `Start`.
async fn bind(connection: &mut PortalConnection) -> Result<()> {
    let session = OwnedObjectPath::try_from(SESSION).unwrap();
    connection.bind_backend(&session).await
}

async fn type_ab(session: &PortalKeyboardSession) -> Result<()> {
    let scope = scope();
    let text = scope.permit(scope.admit_text("ab").unwrap(), Target::Unnamed);
    type_text_with_keysyms(session, text).await
}

/// Neither a chord nor typing sends anything, and both say so.
async fn assert_no_input(portal: &ScriptedPortal, session: &PortalKeyboardSession, reason: &str) {
    let sent = portal.events().len();
    let failure = chord(session, permit()).await.unwrap_err();
    assert!(!failure.committed);
    for error in [failure.error, type_ab(session).await.unwrap_err()] {
        assert!(error.is::<Stopped>(), "{error:#}");
        assert_eq!(error.to_string(), format!("{reason} No input was sent."));
    }
    session.wait_for_input_idle().await;
    assert_eq!(portal.events().len(), sent);
    assert_eq!(session.release_warning(), None);
}

#[tokio::test]
async fn a_backend_that_does_not_answer_first_gets_no_input() {
    for first in [Reads::Nothing, UNKNOWN_OBJECT] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let _backend = Backend::start(&mut portal, [first, first]).await;
        let session = keyboard(&portal.connection);
        assert_no_input(&portal, &session, "The KDE portal backend did not answer.").await;
        assert!(session.is_valid());
    }
}

#[tokio::test]
async fn a_session_ends_with_the_backend_that_opened_it() {
    for replaced in [false, true] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let backend = Backend::start(&mut portal, [Reads::Value, Reads::Value]).await;
        let (keys, buttons) = (keyboard(&portal.connection), pointer(&portal.connection));
        chord(&keys, permit()).await.unwrap();
        let sent = portal.events().len();

        // A read of the new backend would panic.
        let _new = if replaced {
            Some(Backend::run(&portal._bus, []).await)
        } else {
            backend.exit().await;
            None
        };
        wait_until(|| !keys.is_valid() && !buttons.is_valid()).await;
        assert_no_input(&portal, &keys, SESSION_ENDED).await;

        let input_guard = Arc::clone(&buttons.input_lock).lock_owned().await;
        let (start, end) = ((1, 1.0, 1.0), (1, 9.0, 9.0));
        let drag = drag_between(&buttons, input_guard, start, end, permit()).await;
        assert!(drag.is_err());
        let scrolled = scroll(&buttons, None, ScrollDirection::Down, 1, permit()).await;
        let error = scrolled.unwrap_err().to_string();
        assert_eq!(error, format!("{SESSION_ENDED} No input was sent."));
        assert_eq!(portal.events().len(), sent);
    }
}

#[tokio::test]
async fn a_new_backend_is_not_taken_for_the_old_one_before_the_monitor_runs() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let backend = Backend::start(&mut portal, []).await;
    let session = keyboard(&portal.connection);
    portal.connection._monitor.0.abort();
    backend.exit().await;
    let new = Backend::run(&portal._bus, [Reads::Value]).await;
    assert!(session.is_valid());
    assert_no_input(&portal, &session, SESSION_ENDED).await;
    assert!(!session.is_valid());
    assert_eq!(new.unread(), 1);
}

#[tokio::test]
async fn a_session_that_another_backend_opened_is_not_checked() {
    for runs_at_start in [false, true] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        // One that starts later, such as for a file dialog, is not asked at all.
        // One that already runs is asked only whether it has the session, and
        // may freeze after that.
        let backend = if runs_at_start {
            Backend::start_with(&mut portal, UNKNOWN_OBJECT, [Reads::Nothing]).await
        } else {
            bind(&mut portal.connection).await.unwrap();
            assert_eq!(portal.paste().await, (None, None));
            Backend::run(&portal._bus, [Reads::Nothing]).await
        };
        assert_eq!(portal.paste().await, (None, None));
        assert_eq!(backend.unread(), 1);
        assert_eq!(backend.asked(), u64::from(runs_at_start));
        // Nor does its exit change anything.
        backend.exit().await;
        let bus = &portal.connection.bus;
        while KdeBackend::find(bus).await.unwrap().is_some() {
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
        assert_eq!(portal.paste().await, (None, None));
        let buttons = pointer(&portal.connection);
        let input_guard = Arc::clone(&buttons.input_lock).lock_owned().await;
        let (start, end) = ((1, 1.0, 1.0), (1, 9.0, 9.0));
        drag_between(&buttons, input_guard, start, end, permit())
            .await
            .unwrap();
        assert!(portal.connection.is_current());
    }
}

#[tokio::test]
async fn the_exit_of_a_backend_that_does_not_serve_the_session_releases_nothing() {
    let mut portal = ScriptedPortal::start(|event| match event {
        V_UP => Never,
        _ => NOW,
    })
    .await;
    let backend = Backend::start_with(&mut portal, UNKNOWN_OBJECT, []).await;
    let exit = async {
        wait_until(|| portal.events().contains(&V_DOWN)).await;
        backend.exit().await;
    };
    let ((error, warning), ()) = tokio::join!(portal.paste(), exit);
    assert!(error.is_some());
    assert_eq!(warning, Some(UNRELEASED_WARNING));
    assert!(portal.connection.is_current());
}

/// Only the backend's own `UnknownObject` shows that another one serves.
#[tokio::test]
async fn any_other_answer_about_the_session_ties_it_to_the_backend() {
    for answer in [
        Reads::Value,
        Reads::Nothing,
        UNKNOWN_PROPERTY,
        UNKNOWN_INTERFACE,
        Reads::Error("org.freedesktop.DBus.Error.UnknownMethod"),
        Reads::Error("org.freedesktop.DBus.Error.NameHasNoOwner"),
    ] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let started = Instant::now();
        let backend = Backend::start_with(&mut portal, answer, [Reads::Value, Reads::Value]).await;
        assert!(started.elapsed() < Duration::from_secs(1), "{answer:?}");
        assert_eq!(portal.paste().await, (None, None), "{answer:?}");
        assert_eq!((backend.unread(), backend.asked()), (0, 1), "{answer:?}");
        backend.exit().await;
        wait_until(|| !portal.connection.is_current()).await;
    }

    // It leaves instead of answering, so that the bus answers.
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let _backend = Backend::start_with(&mut portal, Reads::Exit, []).await;
    assert!(portal.connection.backend.is_some());
    wait_until(|| !portal.connection.is_current()).await;

    // It has left before the question.
    let backend = Backend::run_with(&portal._bus, UNKNOWN_OBJECT, []).await;
    let found = KdeBackend::find(&portal.connection.bus).await.unwrap();
    backend.exit().await;
    let session = OwnedObjectPath::try_from(SESSION).unwrap();
    assert!(!found.unwrap().lacks_session(&session).await);
}

/// The backend that served `Start` leaves before the question. `taken` says
/// whether a new one has its name by then. That one does not know the session,
/// which must not pass for a session that another backend serves.
async fn restart_backend(bus: &TestBus, taken: bool) -> Option<Backend> {
    Backend::run(bus, []).await.exit().await;
    match taken {
        true => Some(Backend::run_with(bus, UNKNOWN_OBJECT, []).await),
        false => None,
    }
}

#[tokio::test]
async fn a_backend_that_left_before_the_session_was_tied_to_it_ends_the_session() {
    for taken in [true, false] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let new = restart_backend(&portal._bus, taken).await;
        bind(&mut portal.connection).await.unwrap();
        assert!(portal.connection.backend.is_none());
        wait_until(|| !portal.connection.is_current()).await;
        let session = keyboard(&portal.connection);
        assert_no_input(&portal, &session, SESSION_ENDED).await;
        assert!(!session.is_valid());

        // The next call opens a new session, which the new backend serves.
        let Some(new) = new else { continue };
        assert_eq!(new.asked(), 1);
        let next = PortalConnection::open(portal.connection.bus.clone(), true);
        let mut next = next.await.unwrap();
        let path = OwnedObjectPath::try_from(NEXT_SESSION).unwrap();
        next.bind_backend(&path).await.unwrap();
        assert!(next.backend.is_some() && next.is_current());
        assert_eq!(new.asked(), 2);
    }
}

#[tokio::test]
async fn a_backend_that_left_before_the_binding_counts_although_the_monitor_runs_later() {
    for taken in [true, false] {
        let portal = ScriptedPortal::start(|_| NOW).await;
        let bus = portal.connection.bus.clone();
        // The monitor runs only while its own runtime blocks on something.
        let open = move || {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            let connection = runtime.block_on(PortalConnection::open(bus, true));
            (runtime, connection.unwrap())
        };
        let (monitor, mut connection) = tokio::task::spawn_blocking(open).await.unwrap();
        let _new = restart_backend(&portal._bus, taken).await;
        bind(&mut connection).await.unwrap();
        assert!(connection.backend.is_none() && connection.is_current());
        let run = move || monitor.block_on(wait_until(|| !connection.is_current()));
        tokio::task::spawn_blocking(run).await.unwrap();
    }
}

#[tokio::test]
async fn a_bus_that_does_not_answer_does_not_show_that_no_backend_runs() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let backend = Backend::start(&mut portal, [Reads::Nothing]).await;
    portal._bus.signal(libc::SIGSTOP);
    let bound = bind(&mut portal.connection).await;
    let ready = ready_backend(&portal.connection).await.map(|_| ());
    portal._bus.signal(libc::SIGCONT);
    let error = bound.unwrap_err().to_string();
    assert!(error.contains("could not find out"), "{error}");
    let error = ready.unwrap_err().to_string();
    assert!(error.contains("did not answer"), "{error}");
    assert!(portal.connection.is_current());
    drop(backend);
}

#[tokio::test]
async fn a_backend_that_stops_answering_after_the_last_key_warns() {
    for last in [Reads::Nothing, UNKNOWN_OBJECT, UNKNOWN_INTERFACE] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let backend = Backend::start(&mut portal, [Reads::Value, last]).await;
        let (error, warning) = portal.paste().await;
        assert!(error.unwrap().contains("did not confirm"), "{last:?}");
        assert_eq!(warning, Some(UNRELEASED_WARNING), "{last:?}");
        assert_eq!(portal.events(), [&CHORD[..], &[CLOSE]].concat());
        assert_eq!(backend.unread(), 0);
    }

    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let _backend = Backend::start(&mut portal, [Reads::Value, Reads::Nothing]).await;
    let session = keyboard(&portal.connection);
    let error = type_ab(&session).await.unwrap_err().to_string();
    assert!(error.ends_with("input may be partial, inspect before retrying"));
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
}

#[tokio::test]
async fn typing_stops_at_a_character_that_the_portal_never_answers() {
    let (a, b) = (0x61, 0x62);
    let portal = ScriptedPortal::start(move |event| match event {
        (code, 1) if code == a => Never,
        _ => NOW,
    })
    .await;
    let session = keyboard(&portal.connection);
    let error = type_ab(&session).await.unwrap_err().to_string();
    assert!(error.contains("may be partial"), "{error}");
    session.wait_for_input_idle().await;
    let events = portal.events();
    assert!(events.contains(&(a, 0)), "{events:?}");
    assert!(events.iter().all(|(code, _)| *code != b), "{events:?}");
}

#[tokio::test]
async fn the_kde_backend_is_not_asked_on_other_desktops() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let other = PortalConnection::open(portal._bus.connect().await, false);
    portal.connection = other.await.unwrap();
    let backend = Backend::run(&portal._bus, [Reads::Nothing]).await;
    bind(&mut portal.connection).await.unwrap();
    assert_eq!(portal.paste().await, (None, None));
    assert_eq!((backend.unread(), backend.asked()), (1, 0));
    backend.exit().await;
    assert_eq!(portal.paste().await, (None, None));
}

#[tokio::test]
async fn a_backend_that_left_the_bus_holds_no_key() {
    for late in [false, true] {
        let mut portal = ScriptedPortal::start(move |event| match event {
            V_DOWN if late => After(SLOW),
            // The portal does not have to answer for the dead session.
            CLOSE => Never,
            _ => NOW,
        })
        .await;
        let _backend = Backend::start(&mut portal, [Reads::Value, Reads::Exit]).await;
        let (error, warning) = portal.paste().await;
        assert!(error.unwrap().contains("backend stopped"));
        assert_eq!(warning, None);
        assert!(!portal.connection.is_current());
    }
}

/// Runs `then` once the last key is up and `backend` has been asked about it.
async fn paste_then(
    portal: &ScriptedPortal,
    backend: &Backend,
    then: impl std::future::Future<Output = ()>,
) -> (Option<String>, Option<&'static str>) {
    let last_read = async {
        while backend.unread() > 0 {
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
        then.await;
    };
    tokio::join!(portal.paste(), last_read).0
}

#[tokio::test]
async fn a_backend_that_may_still_run_can_still_hold_a_key() {
    // Replaced, but still connected and silent.
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let backend = Backend::start(&mut portal, [Reads::Value, Reads::Nothing]).await;
    let new = Arc::new(Mutex::new(None));
    let replace = async {
        let backend = Backend::run(&portal._bus, []).await;
        *new.lock().unwrap() = Some(backend);
    };
    let (error, warning) = paste_then(&portal, &backend, replace).await;
    assert!(error.unwrap().contains("did not confirm"));
    assert_eq!(warning, Some(UNRELEASED_WARNING));

    // The bus stalls, so it cannot say whether the backend has left.
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let backend = Backend::start(&mut portal, [Reads::Value, Reads::Nothing]).await;
    let stall = async {
        portal._bus.signal(libc::SIGSTOP);
        tokio::time::sleep(Duration::from_millis(1500)).await;
        portal._bus.signal(libc::SIGCONT);
    };
    let (error, warning) = paste_then(&portal, &backend, stall).await;
    assert!(error.unwrap().contains("did not confirm"));
    assert_eq!(warning, Some(UNRELEASED_WARNING));
}

#[tokio::test]
async fn an_unknown_property_is_an_answer_and_an_unknown_interface_ends_the_check() {
    for (reads, unread) in [
        ([UNKNOWN_PROPERTY, UNKNOWN_PROPERTY], 0),
        ([UNKNOWN_INTERFACE, Reads::Nothing], 1),
    ] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let backend = Backend::start(&mut portal, reads).await;
        assert_eq!(portal.paste().await, (None, None));
        assert_eq!(
            (portal.events(), backend.unread()),
            (CHORD.to_vec(), unread)
        );
    }
}

fn key_permit(scope: &CallScope) -> Permit {
    scope.permit(scope.admit_action(), Target::Unnamed)
}

#[tokio::test]
async fn a_cancelled_chord_completes_but_does_not_wait_long_for_replies() {
    for (portal, answered) in [
        (ScriptedPortal::start(|_| NOW).await, true),
        (ScriptedPortal::start(|_| Never).await, false),
    ] {
        let session = keyboard(&portal.connection);
        let scope = scope();
        let modifiers = [PortalKey::Keysym(CONTROL)];
        let cancel = || drop(scope.cancel_on_drop());
        let started = Instant::now();
        let permit = key_permit(&scope);
        let key = PortalKey::Keysym(V);
        let result = press_key_chord(&session, &modifiers, key, false, permit, cancel).await;
        assert!(started.elapsed() < Duration::from_millis(2500));
        session.wait_for_input_idle().await;
        match result {
            Ok(()) => assert!(answered && portal.events() == CHORD),
            Err(failure) => {
                let message = failure.press_key_message();
                assert!(!answered && message.contains("was stopped"), "{message}");
                assert!(message.ends_with(ONLY_MODIFIERS), "{message}");
                assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP, CLOSE]);
                assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
            }
        }
    }
}

#[tokio::test]
async fn a_chord_cancelled_while_the_backend_is_asked_keeps_the_warning() {
    // The grace after the cancellation ends during the last question.
    let mut portal = ScriptedPortal::start(|event| match event {
        V_DOWN => After(Duration::from_millis(700)),
        _ => NOW,
    })
    .await;
    let backend = Backend::start(&mut portal, [Reads::Value, Reads::Nothing]).await;
    let session = keyboard(&portal.connection);
    let scope = scope();
    let modifiers = [PortalKey::Keysym(CONTROL)];
    let key = PortalKey::Keysym(V);
    let permit = key_permit(&scope);
    let cancel = || drop(scope.cancel_on_drop());
    let result = press_key_chord(&session, &modifiers, key, false, permit, cancel).await;
    let message = result.unwrap_err().press_key_message();
    assert!(message.contains("was stopped"), "{message}");
    assert_eq!(backend.unread(), 0);
    session.wait_for_input_idle().await;
    assert_eq!(
        portal.events(),
        [CONTROL_DOWN, V_DOWN, V_UP, V_UP, CONTROL_UP, CLOSE]
    );
    assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
}

#[tokio::test]
async fn an_answer_from_the_backend_does_not_hide_an_earlier_unanswered_event() {
    for (unanswered, warning) in [(false, None), (true, Some(UNRELEASED_WARNING))] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let _backend = Backend::start(&mut portal, [Reads::Value]).await;
        let session = keyboard(&portal.connection);
        let input_guard = Arc::clone(&session.input_lock).lock_owned().await;
        let scope = scope();
        let dispatch = key_permit(&scope).commit().await.unwrap();
        let mut guard = KeyboardReleaseGuard::new(&session, input_guard, dispatch.scope());
        guard.backend = portal.connection.backend.clone();
        guard.unconfirmed = true;
        // The session closes in both cases.
        guard.late = true;
        guard.unanswered = unanswered;
        guard.settle().await.unwrap();
        drop(guard);
        session.wait_for_input_idle().await;
        assert_eq!(session.release_warning(), warning);
    }
}

#[tokio::test]
async fn the_deadline_stops_a_chord_between_keys_unless_its_time_was_reserved() {
    let modifiers = [1, 2, 3, 4, 5, 6].map(PortalKey::Keysym);
    for reserved in [false, true] {
        let portal = ScriptedPortal::start(|_| After(Duration::from_millis(40))).await;
        let session = keyboard(&portal.connection);
        let mut scope = scope();
        expire_in(&mut scope, Duration::from_millis(100));
        let mut permit = key_permit(&scope);
        if reserved {
            permit = permit.reserve(Duration::ZERO);
        }
        let key = PortalKey::Keysym(V);
        let result = press_key_chord(&session, &modifiers, key, true, permit, || {}).await;
        session.wait_for_input_idle().await;
        let events = portal.events();
        let pressed = events.iter().filter(|(_, state)| *state == KEY_PRESSED);
        let pressed: Vec<i32> = pressed.map(|(key, _)| *key).collect();
        assert!(pressed
            .iter()
            .all(|key| events.contains(&(*key, KEY_RELEASED))));
        assert_eq!(session.release_warning(), None);
        if reserved {
            assert_eq!(pressed, [1, 2, 3, 4, 5, 6, V]);
        } else {
            assert!((1..7).contains(&pressed.len()), "{events:?}");
            let failure = result.unwrap_err();
            assert!(failure.error.is::<Stopped>());
            assert_eq!(failure.press_key_message(), failure.error.to_string());
        }
    }
}

#[tokio::test]
async fn a_slow_portal_gets_all_the_text_without_a_held_character() {
    let portal = ScriptedPortal::start(|_| After(SLOW)).await;
    let session = keyboard(&portal.connection);
    let scope = scope();
    let text = scope.permit(scope.admit_text("ab").unwrap(), Target::Unnamed);
    let error = type_text_with_keysyms(&session, text).await.unwrap_err();
    let error = error.to_string();
    assert!(error.contains("answered a key late") && error.contains("All of the text was sent"));
    assert!(error.ends_with("Inspect before retrying"), "{error}");
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), None);
    let (a, b) = (0x61, 0x62);
    assert_eq!(
        portal.events(),
        [(a, 1), (a, 0), (a, 0), (b, 1), (b, 0), (b, 0), CLOSE]
    );
    assert!(portal.held(a) < SHORT_HOLD && portal.held(b) < SHORT_HOLD);
    // The next press waits until every earlier reply is in.
    let events = portal.events.lock().unwrap();
    assert!(events[3].1 - events[2].1 >= SLOW);
}

#[tokio::test]
async fn a_button_warns_when_its_release_is_lost_but_not_when_its_press_was_refused() {
    for (press, release, sent, warning) in [
        (NOW, NOW, true, None),
        (NOW, InvalidSession, false, Some(UNRELEASED_WARNING)),
        (InvalidSession, InvalidSession, false, None),
        // An answered release does not show that it came after the press.
        (Never, NOW, false, Some(UNRELEASED_WARNING)),
        // Nor does an answered second release show that the first one is over.
        (NOW, Never, false, Some(UNRELEASED_WARNING)),
    ] {
        let after_loss = matches!(release, Never);
        let mut answers = HashMap::from([
            ((BTN_LEFT, POINTER_BUTTON_PRESSED), press),
            ((BTN_LEFT, POINTER_BUTTON_RELEASED), release),
        ]);
        let portal = ScriptedPortal::start(move |event| match (event, answers.remove(&event)) {
            (_, Some(answer)) => answer,
            ((BTN_LEFT, _), None) if !after_loss => InvalidSession,
            _ => NOW,
        })
        .await;
        let session = pointer(&portal.connection);
        let input_guard = Arc::clone(&session.input_lock).lock_owned().await;
        let (start, end) = ((1, 1.0, 1.0), (1, 9.0, 9.0));
        let result = drag_between(&session, input_guard, start, end, permit()).await;
        session.wait_for_input_idle().await;
        assert_eq!((result.is_ok(), session.release_warning()), (sent, warning));
    }
}

/// Runs `input` and lets the backend exit while the portal has not yet answered
/// the event numbered `step`. Returns the error, the warning, and the events. The
/// portal answers every release, and the close if `closes`.
async fn lose_backend_at<F: Future<Output = Result<()>>>(
    step: usize,
    monitored: bool,
    closes: bool,
    input: impl FnOnce(PortalPointerSession, OwnedMutexGuard<()>) -> F,
) -> (String, Option<&'static str>, Vec<(i32, u32)>) {
    let mut seen = 0;
    let mut portal = ScriptedPortal::start(move |event| {
        seen += 1;
        match event {
            CLOSE if !closes => Never,
            _ if seen == step + 1 => After(SLOW),
            _ => NOW,
        }
    })
    .await;
    let backend = Backend::start(&mut portal, []).await;
    if !monitored {
        portal.connection._monitor.0.abort();
    }
    let session = pointer(&portal.connection);
    let input_guard = Arc::clone(&session.input_lock).lock_owned().await;
    let leave = async {
        wait_until(|| portal.events().len() > step).await;
        backend.exit().await;
    };
    let (result, ()) = tokio::join!(input(session.clone(), input_guard), leave);
    session.wait_for_input_idle().await;
    let error = result.map_or_else(|error| error.to_string(), |()| "no error".into());
    (error, session.release_warning(), portal.events())
}

const DOWN: (i32, u32) = (BTN_LEFT, POINTER_BUTTON_PRESSED);
const UP: (i32, u32) = (BTN_LEFT, POINTER_BUTTON_RELEASED);
const ENDED: &str = "no longer valid";
const UNCONFIRMED: &str = "nothing confirms the release of a mouse button";

// The cleanup sends the release again after one that proved nothing.

#[tokio::test]
async fn a_drag_warns_if_the_backend_leaves_before_the_release_is_confirmed() {
    const LOST_AT_END: &[(i32, u32)] = &[MOTION, DOWN, MOTION, UP, UP, CLOSE];
    for (step, monitored, expected, reason) in [
        (0, true, &[MOTION][..], ENDED),
        (1, true, &[MOTION, DOWN, UP, CLOSE], ENDED),
        (2, true, LOST_AT_END, UNCONFIRMED),
        (3, true, LOST_AT_END, UNCONFIRMED),
        // The bus knows, although the monitor has not run.
        (1, false, LOST_AT_END, UNCONFIRMED),
        (3, false, LOST_AT_END, UNCONFIRMED),
    ] {
        let drag = |session, guard| async move {
            let (start, end) = ((1, 1.0, 1.0), (1, 9.0, 9.0));
            drag_between(&session, guard, start, end, permit()).await
        };
        for closes in [true, false] {
            let (error, warning, events) = lose_backend_at(step, monitored, closes, drag).await;
            assert_eq!(events, expected, "step {step}");
            assert!(error.contains(reason), "step {step}: {error}");
            let pressed = events.contains(&DOWN);
            assert_eq!(warning, pressed.then_some(UNRELEASED_WARNING));
        }
    }
}

#[tokio::test]
async fn a_click_warns_if_the_backend_leaves_before_the_release_is_confirmed() {
    const LOST: &[(i32, u32)] = &[MOTION, DOWN, UP, UP, CLOSE];
    for (step, monitored, expected, reason) in [
        (0, true, &[MOTION][..], ENDED),
        (1, true, LOST, UNCONFIRMED),
        (2, true, LOST, UNCONFIRMED),
        (1, false, LOST, UNCONFIRMED),
        (2, false, LOST, UNCONFIRMED),
    ] {
        let click = |session, guard| async move {
            let (point, button) = ((1, 1.0, 1.0), PointerButton::Left);
            click_at(&session, guard, point, button, 2, permit()).await
        };
        for closes in [true, false] {
            let (error, warning, events) = lose_backend_at(step, monitored, closes, click).await;
            assert_eq!(events, expected, "step {step}");
            assert!(error.contains(reason), "step {step}: {error}");
            let pressed = events.contains(&DOWN);
            assert_eq!(warning, pressed.then_some(UNRELEASED_WARNING));
        }
    }
}

#[tokio::test]
async fn a_click_with_its_backend_there_gives_no_warning() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let _backend = Backend::start(&mut portal, []).await;
    let session = pointer(&portal.connection);
    let input_guard = Arc::clone(&session.input_lock).lock_owned().await;
    let (point, button) = ((1, 1.0, 1.0), PointerButton::Left);
    click_at(&session, input_guard, point, button, 2, permit())
        .await
        .unwrap();
    session.wait_for_input_idle().await;
    assert_eq!(portal.events(), [MOTION, DOWN, UP, DOWN, UP]);
    assert_eq!(session.release_warning(), None);
}

#[tokio::test]
async fn a_bus_that_cannot_say_does_not_show_that_the_backend_is_there() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    assert!(portal.connection.keeps_backend().await);
    let _backend = Backend::start(&mut portal, []).await;
    assert!(portal.connection.keeps_backend().await);
    portal._bus.signal(libc::SIGSTOP);
    let keeps = portal.connection.keeps_backend().await;
    portal._bus.signal(libc::SIGCONT);
    assert!(!keeps);
    // A replaced backend no longer serves the session, although it still runs.
    let _new = Backend::run(&portal._bus, []).await;
    wait_until(|| !portal.connection.is_current()).await;
    assert!(!portal.connection.keeps_backend().await);
}

#[tokio::test]
async fn a_scroll_that_loses_the_backend_during_its_motion_does_not_scroll() {
    let scroll = |session, _guard| async move {
        let point = Some((1, 1.0, 1.0));
        scroll_at(&session, point, ScrollDirection::Down, 1, permit()).await
    };
    let (error, warning, events) = lose_backend_at(0, true, true, scroll).await;
    assert_eq!(events, [MOTION]);
    assert!(error.contains(ENDED), "{error}");
    assert_eq!(warning, None);
}

#[tokio::test]
async fn a_scroll_without_a_point_checks_its_session_after_the_target() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let backend = Backend::start(&mut portal, []).await;
    let session = pointer(&portal.connection);
    // The backend exits while the target is checked.
    let backend = Arc::new(Mutex::new(Some(backend)));
    let current = Arc::clone(&portal.connection.current);
    let check = move || {
        let (backend, current) = (Arc::clone(&backend), Arc::clone(&current));
        Box::pin(async move {
            let backend = backend.lock().unwrap().take();
            backend.expect("one check too many").exit().await;
            wait_until(|| !current.load(Ordering::Acquire)).await;
            Ok(())
        }) as futures_util::future::BoxFuture<'static, _>
    };
    let scope = scope();
    let permit = scope.permit(scope.admit_action(), Target::Checked(Arc::new(check)));
    let result = scroll_at(&session, None, ScrollDirection::Down, 1, permit).await;
    assert_eq!(portal.events(), []);
    let error = result.unwrap_err().to_string();
    assert!(error.contains(ENDED), "{error}");
}

#[tokio::test]
async fn a_scroll_at_a_point_moves_the_pointer_first() {
    let portal = ScriptedPortal::start(|_| NOW).await;
    let session = pointer(&portal.connection);
    let point = Some((1, 1.0, 1.0));
    scroll_at(&session, point, ScrollDirection::Down, 1, permit())
        .await
        .unwrap();
    assert_eq!(portal.events(), [MOTION, SCROLL]);
}
