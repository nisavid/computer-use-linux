use super::*;
use crate::{
    atspi::tests::TestBus,
    atspi_transport::{connect_address_with_method_timeout, test_bus},
    atspi_tree_impl::{perform_action_on_connection, set_element_value_on_connection},
    input_gate::{testing, CallScope, InputCalls, Target, NULL_IN_VALUE},
};
use std::sync::atomic::{AtomicUsize, Ordering};
use tokio::sync::watch;
use tokio_util::sync::CancellationToken;

const PATH: &str = "/stand/in";
const PID: u32 = 4242;

/// An application whose first change can stay unanswered, like an action that
/// opens a dialog. It answers later changes, and it can also stop answering.
struct StandIn {
    connection: zbus::Connection,
    state: State,
}

#[derive(Clone)]
struct State {
    /// Every call it got.
    calls: Arc<AtomicUsize>,
    /// The changes it got.
    changes: watch::Sender<usize>,
    /// Whether the first change gets its answer.
    finished: watch::Sender<bool>,
    /// Whether anything else gets one.
    responsive: watch::Sender<bool>,
    /// The error that the read before an edit gets.
    read_error: Arc<Mutex<Option<fdo::Error>>>,
}

impl State {
    async fn call(&self) {
        self.calls.fetch_add(1, Ordering::SeqCst);
        wait_for(&self.responsive).await;
    }

    async fn change(&self) -> bool {
        self.call().await;
        let mut first = false;
        self.changes.send_modify(|changes| {
            first = *changes == 0;
            *changes += 1;
        });
        if first {
            wait_for(&self.finished).await;
        }
        true
    }
}

async fn wait_for(flag: &watch::Sender<bool>) {
    flag.subscribe().wait_for(|set| *set).await.unwrap();
}

struct Accessible(State);

#[zbus::interface(name = "org.a11y.atspi.Accessible")]
impl Accessible {
    async fn get_interfaces(&self) -> Vec<&str> {
        self.0.call().await;
        vec!["org.a11y.atspi.Action", "org.a11y.atspi.EditableText"]
    }

    async fn get_role(&self) -> fdo::Result<u32> {
        self.0.call().await;
        let error = self.0.read_error.lock().unwrap().clone();
        error.map_or(Ok(43), Err)
    }
}

struct Action(State);

#[zbus::interface(name = "org.a11y.atspi.Action")]
impl Action {
    async fn get_actions(&self) -> Vec<(&str, &str, &str)> {
        self.0.call().await;
        vec![("click", "", "")]
    }

    #[zbus(property, name = "NActions")]
    fn n_actions(&self) -> i32 {
        1
    }

    async fn do_action(&self, _index: i32) -> bool {
        self.0.change().await
    }
}

struct EditableText(State);

#[zbus::interface(name = "org.a11y.atspi.EditableText")]
impl EditableText {
    async fn set_text_contents(&self, _value: &str) -> bool {
        self.0.change().await
    }
}

impl StandIn {
    async fn start(bus: &TestBus, finished: bool) -> Self {
        let connection = bus.connect().await;
        let state = State {
            calls: Arc::default(),
            changes: watch::Sender::new(0),
            finished: watch::Sender::new(finished),
            responsive: watch::Sender::new(true),
            read_error: Arc::default(),
        };
        let objects = connection.object_server();
        objects.at(PATH, Accessible(state.clone())).await.unwrap();
        objects.at(PATH, Action(state.clone())).await.unwrap();
        objects.at(PATH, EditableText(state.clone())).await.unwrap();
        Self { connection, state }
    }

    fn calls(&self) -> usize {
        self.state.calls.load(Ordering::SeqCst)
    }

    async fn gets_a_call_after(&self, calls: usize) {
        while self.calls() <= calls {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    }

    fn object_ref(&self) -> String {
        format!("{}{PATH}", self.connection.unique_name().unwrap())
    }
}

async fn connect_to(address: &str) -> Result<BoundedConnection> {
    connect_address_with_method_timeout(&address.parse()?, None).await
}

fn begin(server: &InputCalls) -> CallScope {
    server.begin(&CancellationToken::new())
}

/// Do the element's action, on a connection of its own like every edit.
async fn act(bus: &TestBus, scope: &CallScope, object_ref: &str) -> Result<bool, String> {
    let conn = connect_to(&bus.address).await.unwrap();
    let permit = scope.permit(scope.admit_action(), Target::Unnamed);
    perform_action_on_connection(&conn, (object_ref, Some(PID)), None, false, permit)
        .await
        .map(|action| action.ok)
        .map_err(|error| error.to_string())
}

async fn set_text(bus: &TestBus, scope: &CallScope, object_ref: &str) -> Result<(), String> {
    set_value(bus, scope, object_ref, "text").await
}

/// Admit the value first, like the tool does.
async fn set_value(
    bus: &TestBus,
    scope: &CallScope,
    object_ref: &str,
    value: &str,
) -> Result<(), String> {
    let permit = scope.permit(scope.admit_value(value)?, Target::Unnamed);
    let conn = connect_to(&bus.address).await.unwrap();
    set_element_value_on_connection(&conn, (object_ref, Some(PID)), permit)
        .await
        .map(drop)
        .map_err(|error| error.to_string())
}

/// Send an action, and cancel its call once the application has it.
async fn leave_unanswered(bus: &TestBus, server: &InputCalls, app: &StandIn) {
    let scope = begin(server);
    let object_ref = app.object_ref();
    let mut changes = app.state.changes.subscribe();
    changes.mark_unchanged();
    let cancel = async {
        changes.changed().await.unwrap();
        drop(scope.cancel_on_drop());
    };
    let (result, ()) = tokio::join!(act(bus, &scope, &object_ref), cancel);
    let message = result.unwrap_err();
    assert!(message.contains("was cancelled"), "{message}");
    assert!(message.contains(CHANGE_MAY_STILL_APPLY), "{message}");
}

/// Do the element's action in a call of its own that must succeed. Returns the
/// sentence for its reply.
async fn note_of_edit(bus: &TestBus, server: &InputCalls, object_ref: &str) -> Option<String> {
    let scope = begin(server);
    assert_eq!(act(bus, &scope, object_ref).await, Ok(true));
    scope.edits().note()
}

/// Wait until an edit is no longer reported as unconfirmed.
async fn settled(bus: &TestBus, server: &InputCalls, object_ref: &str) {
    let settled = async {
        while note_of_edit(bus, server, object_ref).await.is_some() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    };
    tokio::time::timeout(Duration::from_secs(5), settled)
        .await
        .expect("the earlier edit still counts as unconfirmed");
}

fn refusal() -> String {
    format!("{REFUSAL} No input was sent.")
}

/// The reply to an edit must have this sentence, exactly.
#[test]
fn the_reply_names_the_unconfirmed_edit() {
    assert_eq!(UNCONFIRMED, "An earlier accessibility edit to this application is still unconfirmed. It may have opened a dialog.");
}

#[tokio::test]
async fn an_application_that_still_answers_reads_gets_the_next_edits() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, false).await;
    let app_ref = app.object_ref();
    let server = InputCalls::default();
    leave_unanswered(&bus, &server, &app).await;

    for _ in 0..2 {
        let note = note_of_edit(&bus, &server, &app_ref).await;
        assert_eq!(note.as_deref(), Some(UNCONFIRMED));
    }
    let scope = begin(&server);
    set_text(&bus, &scope, &app_ref).await.unwrap();
    // The sentence takes the place of the one for keyboard and pointer input.
    scope.edits().name_element(&app_ref);
    assert_eq!(scope.edits().note().as_deref(), Some(UNCONFIRMED));
    assert_eq!(*app.state.changes.borrow(), 4);
    // Another server has sent no edit.
    let other = InputCalls::default();
    assert_eq!(note_of_edit(&bus, &other, &app_ref).await, None);

    app.state.finished.send_replace(true);
    settled(&bus, &server, &app_ref).await;
}

#[tokio::test]
async fn an_application_that_answers_nothing_gets_no_further_edit() {
    let bus = TestBus::start();
    let hung = StandIn::start(&bus, false).await;
    let other = StandIn::start(&bus, true).await;
    let server = InputCalls::default();
    let hung_ref = hung.object_ref();
    leave_unanswered(&bus, &server, &hung).await;
    hung.state.responsive.send_replace(false);

    let calls = hung.calls();
    let started = Instant::now();
    let action = act(&bus, &begin(&server), &hung_ref).await.map(drop);
    let text = set_text(&bus, &begin(&server), &hung_ref).await;
    assert_eq!([action, text], [Err(refusal()), Err(refusal())]);
    assert!(started.elapsed() < 3 * READ_TIMEOUT);
    assert_eq!(hung.calls(), calls + 2, "more than one read was sent");
    assert_eq!(*hung.state.changes.borrow(), 1);

    // The wait for the read ends with the call.
    let scope = begin(&server);
    let started = Instant::now();
    let cancel = async {
        hung.gets_a_call_after(calls + 2).await;
        drop(scope.cancel_on_drop());
    };
    let (result, ()) = tokio::join!(act(&bus, &scope, &hung_ref), cancel);
    let cancelled = crate::input_gate::INPUT_CANCELLED.to_string();
    assert_eq!(result, Err(cancelled));
    assert!(started.elapsed() < READ_TIMEOUT);

    // The other application is not held up.
    let others = async {
        let scope = begin(&server);
        assert_eq!(act(&bus, &scope, &other.object_ref()).await, Ok(true));
        set_text(&bus, &scope, &other.object_ref()).await.unwrap();
        assert_eq!(scope.edits().note(), None);
    };
    tokio::time::timeout(READ_TIMEOUT, others)
        .await
        .expect("the other application was held up");

    hung.state.responsive.send_replace(true);
    hung.state.finished.send_replace(true);
    settled(&bus, &server, &hung_ref).await;
}

#[tokio::test]
async fn an_edit_answered_during_the_read_is_not_called_unconfirmed() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, false).await;
    let app_ref = app.object_ref();
    let server = InputCalls::default();
    leave_unanswered(&bus, &server, &app).await;
    app.state.responsive.send_replace(false);

    let calls = app.calls();
    let recover = async {
        app.gets_a_call_after(calls).await;
        app.state.finished.send_replace(true);
        while begin(&server).edits().needs_read(&app_ref) {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        app.state.responsive.send_replace(true);
    };
    let (note, ()) = tokio::join!(note_of_edit(&bus, &server, &app_ref), recover);
    assert_eq!(note, None);
}

#[tokio::test]
async fn an_answered_edit_leaves_nothing_behind() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, true).await;
    let server = InputCalls::default();
    for _ in 0..3 {
        // The next edit follows at once.
        let note = note_of_edit(&bus, &server, &app.object_ref()).await;
        assert_eq!(note, None);
    }
}

/// dbus-daemon drops the connection that sends one, so the application would
/// never get the edit.
#[tokio::test]
async fn a_value_with_a_null_character_is_refused_and_not_recorded() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, true).await;
    let app_ref = app.object_ref();
    let server = InputCalls::default();
    let refused = set_value(&bus, &begin(&server), &app_ref, "a\0b").await;
    assert_eq!(refused, Err(NULL_IN_VALUE.to_string()));
    assert_eq!(app.calls(), 0);
    let scope = begin(&server);
    set_text(&bus, &scope, &app_ref).await.unwrap();
    assert_eq!(scope.edits().note(), None);
}

#[tokio::test]
async fn a_value_with_a_null_character_leaves_an_earlier_record_as_it_was() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, false).await;
    let app_ref = app.object_ref();
    let server = InputCalls::default();
    leave_unanswered(&bus, &server, &app).await;

    let calls = app.calls();
    let scope = begin(&server);
    let refused = set_value(&bus, &scope, &app_ref, "a\0b").await;
    assert_eq!(refused, Err(NULL_IN_VALUE.to_string()));
    assert_eq!(scope.edits().note(), None);
    assert_eq!(app.calls(), calls, "the application was asked");
    let note = note_of_edit(&bus, &server, &app_ref).await;
    assert_eq!(note.as_deref(), Some(UNCONFIRMED));

    // Only the earlier edit was recorded, so its answer ends the record.
    app.state.finished.send_replace(true);
    settled(&bus, &server, &app_ref).await;
}

#[tokio::test]
async fn an_application_that_leaves_and_comes_back_accepts_edits() {
    let bus = TestBus::start();
    let server = InputCalls::default();
    let leaving = StandIn::start(&bus, false).await;
    let leaving_ref = leaving.object_ref();
    let mut changes = leaving.state.changes.subscribe();
    let leave = async {
        changes.changed().await.unwrap();
        leaving.connection.close().await.unwrap();
    };
    let scope = begin(&server);
    let (result, ()) = tokio::join!(act(&bus, &scope, &leaving_ref), leave);
    let message = result.unwrap_err();
    assert!(message.contains(CHANGE_MAY_STILL_APPLY), "{message}");

    // Another process can get the same process id.
    let edits = begin(&server).edits().clone();
    edits.name_window(Some(PID));
    assert_eq!(edits.note(), None);
    let back = StandIn::start(&bus, true).await;
    let note = note_of_edit(&bus, &server, &back.object_ref()).await;
    assert_eq!(note, None);
}

/// A bus that gives up on an answer after 200 ms, and an application that has
/// left an edit unanswered for longer. at-spi2 gives dbus-daemon such a limit.
/// The bus then says that no answer came, but the application is still there.
async fn given_up(name: &str) -> (TestBus, StandIn, InputCalls) {
    given_up_with_rule(name, "").await
}

/// The same with one more rule in the policy of the bus.
async fn given_up_with_rule(name: &str, rule: &str) -> (TestBus, StandIn, InputCalls) {
    let bus = bus_that_gives_up(name, rule);
    let app = StandIn::start(&bus, false).await;
    let server = InputCalls::default();
    give_up(&bus, &server, &app).await;
    (bus, app, server)
}

fn bus_that_gives_up(name: &str, rule: &str) -> TestBus {
    let folder = std::env::temp_dir();
    let config = folder.join(format!("cul-{name}-{}.conf", std::process::id()));
    let listen = folder.display();
    std::fs::write(
        &config,
        format!(
            r#"<busconfig><type>session</type><listen>unix:tmpdir={listen}</listen>
            <policy context="default"><allow own="*"/><allow send_destination="*"/>
            <allow receive_sender="*"/>{rule}</policy><limit name="reply_timeout">200</limit></busconfig>"#
        ),
    )
    .unwrap();
    let bus = TestBus::start_with(&format!("--config-file={}", config.display()));
    std::fs::remove_file(&config).unwrap();
    bus
}

/// Send an action that the application leaves unanswered until the bus gives up.
async fn give_up(bus: &TestBus, server: &InputCalls, app: &StandIn) {
    let edit = act(bus, &begin(server), &app.object_ref()).await;
    let message = edit.unwrap_err();
    assert!(message.contains(CHANGE_MAY_STILL_APPLY), "{message}");
}

#[tokio::test]
async fn an_application_that_recovers_after_the_bus_gave_up_accepts_edits() {
    let (bus, hung, server) = given_up("recovers").await;
    let hung_ref = hung.object_ref();
    // Only an element still tells that input is for this application.
    let edits = begin(&server).edits().clone();
    edits.name_window(Some(PID));
    assert_eq!(edits.note(), None);
    edits.name_element(&hung_ref);
    assert_eq!(edits.note().as_deref(), Some(WARNING));

    // The bus gives up on the read as well, which is no answer either.
    hung.state.responsive.send_replace(false);
    for _ in 0..2 {
        let refused = act(&bus, &begin(&server), &hung_ref).await;
        assert_eq!(refused, Err(refusal()));
    }

    hung.state.responsive.send_replace(true);
    let note = note_of_edit(&bus, &server, &hung_ref).await;
    assert_eq!(note.as_deref(), Some(UNCONFIRMED));
    // The first successful read ended the record.
    assert_eq!(note_of_edit(&bus, &server, &hung_ref).await, None);
}

#[tokio::test]
async fn an_error_lets_one_edit_go_but_keeps_the_record() {
    let (bus, app, server) = given_up("error").await;
    let app_ref = app.object_ref();
    let missing = fdo::Error::UnknownObject("no such object".to_string());
    *app.state.read_error.lock().unwrap() = Some(missing);
    for _ in 0..2 {
        let note = note_of_edit(&bus, &server, &app_ref).await;
        assert_eq!(note.as_deref(), Some(UNCONFIRMED));
    }
    // The next edit asks again, and is refused without an answer.
    app.state.responsive.send_replace(false);
    let refused = act(&bus, &begin(&server), &app_ref).await;
    assert_eq!(refused, Err(refusal()));

    app.state.responsive.send_replace(true);
    *app.state.read_error.lock().unwrap() = None;
    let note = note_of_edit(&bus, &server, &app_ref).await;
    assert_eq!(note.as_deref(), Some(UNCONFIRMED));
    assert_eq!(note_of_edit(&bus, &server, &app_ref).await, None);
}

#[tokio::test]
async fn an_application_that_is_gone_ends_its_record() {
    let (bus, app, server) = given_up("gone").await;
    let app_ref = app.object_ref();
    app.connection.close().await.unwrap();
    assert!(begin(&server).edits().needs_read(&app_ref));
    // The edit fails as it does for a server without a record.
    let scope = begin(&server);
    let result = act(&bus, &scope, &app_ref).await;
    let without = act(&bus, &begin(&InputCalls::default()), &app_ref).await;
    assert!(result.is_err());
    assert_eq!(result, without);
    assert_eq!(scope.edits().note(), None);
    assert!(!begin(&server).edits().needs_read(&app_ref));
}

/// Only the bus can say that an application is gone.
#[tokio::test]
async fn an_application_that_sends_the_error_of_the_bus_keeps_its_record() {
    let (bus, app, server) = given_up("imitates").await;
    let app_ref = app.object_ref();
    let imitated = fdo::Error::ServiceUnknown("no such name".to_string());
    *app.state.read_error.lock().unwrap() = Some(imitated);
    let note = note_of_edit(&bus, &server, &app_ref).await;
    assert_eq!(note.as_deref(), Some(UNCONFIRMED));
    assert!(begin(&server).edits().needs_read(&app_ref));
}

/// The bus refuses to say whether the application is gone.
#[tokio::test]
async fn a_record_stays_if_the_bus_does_not_say_who_is_gone() {
    let rule = r#"<deny send_destination="org.freedesktop.DBus"
        send_interface="org.freedesktop.DBus" send_member="NameHasOwner"/>"#;
    let (bus, app, server) = given_up_with_rule("denied", rule).await;
    let app_ref = app.object_ref();
    app.connection.close().await.unwrap();
    let scope = begin(&server);
    let error = act(&bus, &scope, &app_ref).await.unwrap_err();
    assert_ne!(error, refusal());
    assert_eq!(scope.edits().note().as_deref(), Some(UNCONFIRMED));
    assert!(begin(&server).edits().needs_read(&app_ref));
}

/// The application answers the read with an error, but the bus says nothing.
#[tokio::test]
async fn a_record_stays_if_the_bus_does_not_answer_in_time() {
    let bus = test_bus::TestBus::new();
    let (conn, mut peer) = bus.connect(None).await;
    let server = InputCalls::default();
    let scope = begin(&server);
    let app_ref = ":1.9/stand/in";
    let guid = conn.server_guid().clone();
    let records = &scope.edits().unanswered.0;
    let given_up = (app_of(app_ref).to_string(), guid);
    records.lock().unwrap().given_up.extend([given_up]);

    let started = Instant::now();
    scope.edits().check(&scope, &conn, app_ref).await.unwrap();
    assert!(started.elapsed() < 2 * READ_TIMEOUT);
    assert!(peer.waiting.try_recv().is_ok(), "the bus was not asked");
    assert_eq!(scope.edits().note().as_deref(), Some(UNCONFIRMED));
    assert!(begin(&server).edits().needs_read(app_ref));
}

/// Unique names start again on another bus.
#[tokio::test]
async fn a_record_from_another_bus_is_ignored() {
    let (_first, before, server) = given_up("replaced").await;
    let second = TestBus::start();
    let after = StandIn::start(&second, true).await;
    assert_eq!(after.object_ref(), before.object_ref());
    let note = note_of_edit(&second, &server, &after.object_ref()).await;
    assert_eq!(note, None);
}

/// An edit from the replaced bus fails only after one on the new bus has.
#[tokio::test]
async fn a_late_failure_on_a_replaced_bus_keeps_the_record_of_the_new_one() {
    let server = InputCalls::default();
    let first = TestBus::start();
    let before = StandIn::start(&first, false).await;
    leave_unanswered(&first, &server, &before).await;
    let second = bus_that_gives_up("late", "");
    let after = StandIn::start(&second, false).await;
    assert_eq!(after.object_ref(), before.object_ref());
    give_up(&second, &server, &after).await;

    before.connection.close().await.unwrap();
    let edits = begin(&server).edits().clone();
    let failed = async {
        while edits.unanswered.0.lock().unwrap().waiting(|_| true) {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    };
    tokio::time::timeout(Duration::from_secs(5), failed)
        .await
        .expect("the edit on the replaced bus still waits");

    // The next edit is sent only after a read.
    let note = note_of_edit(&second, &server, &after.object_ref()).await;
    assert_eq!(note.as_deref(), Some(UNCONFIRMED));
}

#[tokio::test]
async fn a_successful_read_ends_only_the_record_of_its_own_bus() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, true).await;
    let app_ref = app.object_ref();
    let server = InputCalls::default();
    let edits = begin(&server).edits().clone();
    let record = |bus: OwnedGuid| {
        let record = (app_of(&app_ref).to_string(), bus);
        let mut records = edits.unanswered.0.lock().unwrap();
        records.given_up.extend([record]);
    };
    let conn = connect_to(&bus.address).await.unwrap();
    record(conn.server_guid().clone());
    app.state.responsive.send_replace(false);

    // An edit from another bus fails during the read.
    let replaced = zbus::Guid::from_static_str("0123456789abcdef0123456789abcdef").unwrap();
    let replaced = OwnedGuid::from(replaced);
    let fail = async {
        app.gets_a_call_after(0).await;
        record(replaced.clone());
        app.state.responsive.send_replace(true);
    };
    let (note, ()) = tokio::join!(note_of_edit(&bus, &server, &app_ref), fail);
    assert_eq!(note.as_deref(), Some(UNCONFIRMED));
    let given_up = std::mem::take(&mut edits.unanswered.0.lock().unwrap().given_up);
    let left: Vec<_> = given_up.into_iter().collect();
    assert_eq!(left, [(app_of(&app_ref).to_string(), replaced)]);
}

#[tokio::test]
async fn a_connection_lost_after_the_change_was_sent_leaves_it_unanswered() {
    let bus = test_bus::TestBus::new();
    let (conn, mut peer) = bus.connect(None).await;
    let server = InputCalls::default();
    let scope = begin(&server);
    let dispatch = testing::permit().commit().await.unwrap();
    let element = (":1.9/stand/in", None);
    let send = |change| {
        let failure = "failed to set it".to_string();
        scope
            .edits()
            .send(&dispatch, &conn, element, failure, change)
    };
    let wait = |conn: BoundedConnection| async move { test_bus::call(&conn, "Wait").await };
    let lose = async {
        peer.waiting.recv().await.unwrap();
        peer.send(&test_bus::zero_serial_message());
    };
    let (result, ()) = tokio::join!(send(wait(conn.clone())), lose);
    let message = result.unwrap_err().to_string();
    assert_eq!(message, no_answer("failed to set it"));
    assert!(begin(&server).edits().needs_read(element.0));

    // The connection is gone before the next one, which is not sent.
    let message = send(wait(conn.clone())).await.unwrap_err().to_string();
    assert!(message.ends_with("was lost. No input was sent."));
}

/// The call stops after its commit, before the change is first polled. The test
/// has one thread, so a task that `send` spawned could run only after that.
#[tokio::test]
async fn a_call_that_stopped_before_the_change_sends_nothing() {
    let bus = test_bus::TestBus::new();
    let element = (":1.9/stand/in", None);
    let cancelled = testing::permit().commit().await.unwrap();
    drop(cancelled.scope().cancel_on_drop());
    let mut expired = testing::permit().commit().await.unwrap();
    testing::expire_dispatch_in(&mut expired, Duration::ZERO);
    for (dispatch, why) in [(cancelled, "cancelled"), (expired, "60-second deadline")] {
        let (conn, _peer) = bus.connect(None).await;
        let server = InputCalls::default();
        let scope = begin(&server);
        let polls = Arc::new(AtomicUsize::new(0));
        let polled = polls.clone();
        let change = async move {
            polled.fetch_add(1, Ordering::SeqCst);
            std::future::pending::<zbus::Result<()>>().await
        };
        let failure = "failed to set it".to_string();
        let result = scope
            .edits()
            .send(&dispatch, &conn, element, failure, change)
            .await;
        let message = result.unwrap_err().to_string();
        assert!(message.contains(why), "{message}");
        assert!(message.contains("No input was sent."), "{message}");
        assert!(!message.contains(CHANGE_MAY_STILL_APPLY), "{message}");
        for _ in 0..10 {
            tokio::task::yield_now().await;
        }
        assert_eq!(polls.load(Ordering::SeqCst), 0, "{why}: the edit was sent");
        assert!(!begin(&server).edits().needs_read(element.0));
    }
}

/// Send a change over a socket that takes only `room` bytes of it, until the call
/// ends. The socket then takes the rest, but the application must get nothing.
async fn is_cut_off(room: usize, dispatch: Dispatch, end: impl FnOnce(), why: &str) {
    let bus = test_bus::TestBus::new();
    let (conn, mut peer, socket) = bus.connect_limited().await;
    let server = InputCalls::default();
    let scope = begin(&server);
    let element = (":1.9/stand/in", None);
    let caller = conn.clone();
    let change = async move { test_bus::call(&caller, "Wait").await };
    let failure = "failed to set it".to_string();
    socket.send_replace(room);
    let send = scope
        .edits()
        .send(&dispatch, &conn, element, failure, change);
    let end = async {
        let mut left = socket.subscribe();
        left.wait_for(|left| *left == 0).await.unwrap();
        end();
    };
    let (result, ()) = tokio::join!(send, end);
    socket.send_replace(usize::MAX);

    let got = tokio::time::timeout(Duration::from_millis(500), peer.waiting.recv()).await;
    assert!(
        got.is_err(),
        "the application got the change ({room} bytes)"
    );
    assert_eq!(*socket.borrow(), usize::MAX, "more was written");
    tokio::time::timeout(Duration::from_secs(5), conn.closed())
        .await
        .expect("the connection stayed open");
    let message = result.unwrap_err().to_string();
    assert!(message.contains(why), "{message}");
    assert!(message.contains("No input was sent."), "{message}");
    assert!(!message.contains(CHANGE_MAY_STILL_APPLY), "{message}");
    assert!(!begin(&server).edits().needs_read(element.0));
}

#[tokio::test]
async fn a_change_cut_off_by_a_cancellation_is_never_delivered() {
    for room in [0, 40] {
        let dispatch = testing::permit().commit().await.unwrap();
        let cancel = dispatch.scope().cancel_on_drop();
        is_cut_off(room, dispatch, || drop(cancel), "cancelled").await;
    }
}

#[tokio::test]
async fn a_change_cut_off_by_the_deadline_is_never_delivered() {
    for room in [0, 40] {
        let mut dispatch = testing::permit().commit().await.unwrap();
        testing::expire_dispatch_in(&mut dispatch, Duration::from_secs(1));
        is_cut_off(room, dispatch, || {}, "60-second deadline").await;
    }
}

#[tokio::test]
async fn an_error_from_the_application_is_an_answer() {
    let bus = TestBus::start();
    let app = StandIn::start(&bus, true).await;
    let conn = connect_to(&bus.address).await.unwrap();
    let scope = testing::scope();
    let dispatch = testing::permit().commit().await.unwrap();
    let object_ref = app.object_ref();
    let destination = app.connection.unique_name().unwrap().to_owned();
    let caller = conn.clone();
    let change = async move {
        caller
            .call_method(Some(&destination), "/none", Some("a.b"), "C", &())
            .await
    };
    let element = (object_ref.as_str(), None);
    let failure = "failed".to_string();
    let result = scope
        .edits()
        .send(&dispatch, &conn, element, failure, change)
        .await;
    assert_eq!(result.unwrap_err().to_string(), "failed");
    assert!(!scope.edits().needs_read(&object_ref));

    // It also counts as the answer to the read before the next edit.
    let _edit = scope.edits().hold(&object_ref, None);
    let missing = format!("{}/none", app_of(&object_ref));
    scope.edits().check(&scope, &conn, &missing).await.unwrap();
    assert_eq!(scope.edits().note().as_deref(), Some(UNCONFIRMED));
}

#[tokio::test]
async fn other_input_is_told_only_about_what_it_named() {
    let server = InputCalls::default();
    let _edit = begin(&server).edits().hold(":1.7/a", Some(PID));
    let _unknown = begin(&server).edits().hold(":1.8/a", None);
    let told = |name: &dyn Fn(&CallEdits)| {
        let scope = begin(&server);
        name(scope.edits());
        scope.edits().note().as_deref() == Some(WARNING)
    };
    assert!(told(&|edits| edits.name_element(":1.7/another/element")));
    assert!(told(&|edits| edits.name_window(Some(PID))));
    assert!(!told(&|_| {}));
    assert!(!told(&|edits| edits.name_element(":1.77/a")));
    assert!(!told(&|edits| edits.name_window(Some(PID + 1))));
    assert!(!told(&|edits| edits.name_window(None)));
}
