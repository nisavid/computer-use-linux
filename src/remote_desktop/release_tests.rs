//! What reaches a slow, frozen, or lossy portal, and what the caller learns.

use super::{
    owner_tests::{keyboard, pointer, TestBus, SESSION},
    *,
};
use crate::input_gate::{
    testing::{expire_in, permit, scope},
    CallScope, Permit, Stopped, Target,
};
use std::{collections::VecDeque, sync::Mutex, time::Instant};
use zbus::{message::Type, Message, MessageStream};

const CONTROL: i32 = 0xffe3;
const V: i32 = 0x76;
const CLOSE: (i32, u32) = (0, 2);

enum Answer {
    After(Duration),
    /// As xdg-desktop-portal answers once the session has ended.
    InvalidSession,
    Never,
}
use Answer::{After, InvalidSession, Never};
const NOW: Answer = After(Duration::ZERO);

type Events = Arc<Mutex<Vec<((i32, u32), Instant)>>>;

/// Records each key or button event, and a session close as `CLOSE`.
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
                    "NotifyPointerMotionAbsolute" => (0, 10),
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
        let connection = PortalConnection::new(bus.connect().await).await.unwrap();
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
async fn one_late_reply_is_reported_and_ends_the_session() {
    for late in CHORD {
        let portal =
            ScriptedPortal::start(move |event| if event == late { After(SLOW) } else { NOW }).await;
        let (error, warning) = portal.paste().await;
        assert!(error.unwrap().contains("answered a key late"), "{late:?}");
        assert_eq!(warning, None, "{late:?}");
        assert_eq!(portal.events().last(), Some(&CLOSE), "{late:?}");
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
    let error = format!("{:#}", failure.error);
    assert!(error.contains("was not sent") && error.contains("timed out"));
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
    assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP, CLOSE]);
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
const UNKNOWN_PROPERTY: Reads = Reads::Error("org.freedesktop.DBus.Error.UnknownProperty");
const UNKNOWN_INTERFACE: Reads = Reads::Error("org.freedesktop.DBus.Error.UnknownInterface");
const UNKNOWN_OBJECT: Reads = Reads::Error("org.freedesktop.DBus.Error.UnknownObject");

struct Backend {
    unread: Arc<Mutex<VecDeque<Reads>>>,
}

impl Backend {
    async fn start(portal: &mut ScriptedPortal, reads: impl IntoIterator<Item = Reads>) -> Self {
        const NAME: &str = "org.freedesktop.impl.portal.desktop.kde";
        portal.connection.kde = true;
        let service = portal._bus.connect().await;
        service.request_name(NAME).await.unwrap();
        let unread = Arc::new(Mutex::new(reads.into_iter().collect::<VecDeque<_>>()));
        let answers = Arc::clone(&unread);
        let mut incoming = MessageStream::from(&service);
        tokio::spawn(async move {
            while let Some(Ok(message)) = incoming.next().await {
                if message.message_type() != Type::MethodCall {
                    continue;
                }
                let asked: (String, String) = message.body().deserialize().unwrap();
                assert_eq!(asked.0, "org.freedesktop.impl.portal.RemoteDesktop");
                assert_eq!(asked.1, "AvailableDeviceTypes");
                let answer = answers.lock().unwrap().pop_front();
                let header = message.header();
                let reply = match answer.expect("one read too many") {
                    Reads::Value => Message::method_return(&header).build(&Variant::from(3u32)),
                    Reads::Error(name) => Message::error(&header, name).build(&"no"),
                    Reads::Nothing => continue,
                    Reads::Exit => {
                        service.release_name(NAME).await.unwrap();
                        continue;
                    }
                };
                service.send(&reply.unwrap()).await.unwrap();
            }
        });
        Self { unread }
    }

    fn unread(&self) -> usize {
        self.unread.lock().unwrap().len()
    }
}

#[tokio::test]
async fn a_backend_that_does_not_answer_first_gets_no_input() {
    for first in [Reads::Nothing, UNKNOWN_OBJECT, Reads::Exit] {
        let mut portal = ScriptedPortal::start(|_| NOW).await;
        let _backend = Backend::start(&mut portal, [first]).await;
        let session = keyboard(&portal.connection);
        let failure = chord(&session, permit()).await.unwrap_err();
        assert!(!failure.committed && failure.error.is::<Stopped>());
        let message = failure.error.to_string();
        assert!(message.ends_with("No input was sent."), "{message}");
        assert!(portal.events().is_empty() && session.is_valid());
    }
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
    let scope = scope();
    let text = scope.permit(scope.admit_text("ab").unwrap(), Target::Unnamed);
    assert!(type_text_with_keysyms(&session, text).await.is_err());
    session.wait_for_input_idle().await;
    assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
}

#[tokio::test]
async fn the_kde_backend_is_not_asked_on_other_desktops() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let backend = Backend::start(&mut portal, [Reads::Nothing]).await;
    portal.connection.kde = false;
    assert_eq!(portal.paste().await, (None, None));
    assert_eq!(backend.unread(), 1);
}

#[tokio::test]
async fn a_backend_that_left_the_bus_holds_nothing() {
    let mut portal = ScriptedPortal::start(|_| NOW).await;
    let _backend = Backend::start(&mut portal, [Reads::Value, Reads::Exit]).await;
    let (error, warning) = portal.paste().await;
    assert!(error.unwrap().contains("backend stopped"));
    assert_eq!(warning, None);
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
                let message = failure.error.to_string();
                assert!(!answered && message.contains("was stopped"), "{message}");
                assert_eq!(portal.events(), [CONTROL_DOWN, CONTROL_UP, CLOSE]);
                assert_eq!(session.release_warning(), Some(UNRELEASED_WARNING));
            }
        }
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
            assert!(result.unwrap_err().error.is::<Stopped>());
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
    assert!(error.to_string().contains("answered a key late"));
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
    ] {
        let mut answers = HashMap::from([
            ((BTN_LEFT, POINTER_BUTTON_PRESSED), press),
            ((BTN_LEFT, POINTER_BUTTON_RELEASED), release),
        ]);
        let portal = ScriptedPortal::start(move |event| match event {
            (BTN_LEFT, _) => answers.remove(&event).unwrap_or(InvalidSession),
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
