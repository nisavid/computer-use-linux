//! The gate between a tool call and the sinks that send its input.
//!
//! A [`CallScope`] carries one call's cancellation and deadline. Its `admit_*`
//! methods apply the size limits before anything waits or changes.
//! [`CallScope::permit`] turns that [`Admission`] into one [`Permit`] for the
//! route's sink. The permit owns the admitted text, so a sink sends what was
//! admitted. [`Permit::commit`] is the sink's last step before its first
//! irreversible write: it checks cancellation, the deadline, and the target.
//!
//! The [`Dispatch`] it returns lets a sink stop between steps. Releasing a key
//! or button and restoring the clipboard need no permit: they must run after a
//! cancellation too, and each has its own bound.
//!
//! Every input route uses the gate. Window changes and screen capture do not.
//! `tests/input_sinks.rs` lists the functions that name a known sink.

use crate::unanswered_edits::{CallEdits, UnansweredEdits};
use futures_util::future::BoxFuture;
use std::{
    fmt,
    future::Future,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};
use tokio::{
    sync::watch,
    time::{sleep_until, Instant},
};
use tokio_util::sync::{CancellationToken, DropGuard};

pub(crate) const TYPE_TEXT_MAX_CHARS: usize = 1000;
pub(crate) const TYPE_TEXT_MAX_BYTES: usize = 4000;
pub(crate) const SET_VALUE_MAX_BYTES: usize = 64 * 1024;
pub(crate) const NULL_IN_VALUE: &str =
    "value contains a null character (U+0000), which D-Bus text cannot carry. No input was sent.";
/// How long one call may take, from its start: waiting for other input counts.
pub(crate) const INPUT_CALL_TIMEOUT: Duration = Duration::from_secs(60);
pub(crate) const INPUT_CANCELLED: &str = "Input cancelled before dispatch. No input was sent.";
/// Follows every report of a change that was sent and got no answer.
pub(crate) const CHANGE_MAY_STILL_APPLY: &str =
    "The change may have been applied, or may still be applied later; inspect before retrying.";

/// The input calls of one server. Stopping it cancels every call it has
/// started and every call it starts later.
#[derive(Clone, Default)]
pub(crate) struct InputCalls {
    stop: CancellationToken,
    active: watch::Sender<usize>,
    unanswered: UnansweredEdits,
}

/// Counts a call as active until its last scope clone drops.
struct ActiveCall(watch::Sender<usize>);

impl Drop for ActiveCall {
    fn drop(&mut self) {
        self.0.send_modify(|active| *active -= 1);
    }
}

impl InputCalls {
    /// Start a call and its deadline. `request` is one source of cancellation;
    /// the scope has its own token, so cancelling it leaves the request alone.
    ///
    /// rmcp also cancels the request token after a normal response. Cleanup
    /// that can outlive the response must not depend on this scope.
    pub(crate) fn begin(&self, request: &CancellationToken) -> CallScope {
        self.active.send_modify(|active| *active += 1);
        CallScope {
            cancel: request.child_token(),
            stop: self.stop.clone(),
            deadline: Instant::now() + INPUT_CALL_TIMEOUT,
            account: Arc::default(),
            edits: CallEdits::new(self.unanswered.clone()),
            _active: Arc::new(ActiveCall(self.active.clone())),
        }
    }

    /// The token that stops every call.
    pub(crate) fn stop_token(&self) -> CancellationToken {
        self.stop.clone()
    }

    /// Wait until no call holds a scope, so that cleanup has finished. Returns
    /// false if that takes longer than `limit`.
    pub(crate) async fn wait_idle(&self, limit: Duration) -> bool {
        let mut active = self.active.subscribe();
        let idle = async { active.wait_for(|active| *active == 0).await.is_ok() };
        tokio::time::timeout(limit, idle).await.unwrap_or(false)
    }
}

/// One tool call's cancellation, deadline, and text account.
///
/// Clones share all of them, so one scope can go to the steps of a call, a
/// spawned task, or a blocking closure. Pass it explicitly: a task-local does
/// not cross `tokio::spawn` or `spawn_blocking`. A task that must finish before
/// the server exits holds a clone.
#[derive(Clone)]
pub(crate) struct CallScope {
    cancel: CancellationToken,
    stop: CancellationToken,
    deadline: Instant,
    account: Arc<Mutex<TextAccount>>,
    edits: CallEdits,
    _active: Arc<ActiveCall>,
}

/// Text handed to sinks. It counts what was committed, not what landed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct TextAccount {
    calls: usize,
    chars: usize,
    bytes: usize,
}

/// Input that passed its limits. It can become at most one permit.
pub(crate) struct Admission {
    text: Option<String>,
}

/// What the call named as its target.
#[derive(Clone)]
pub(crate) enum Target {
    /// The call named none: a screen point, or whatever has the focus.
    Unnamed,
    /// Checked again at commit.
    Checked(TargetCheck),
}

type TargetCheck = Arc<dyn Fn() -> BoxFuture<'static, Result<(), String>> + Send + Sync>;

/// A one-shot right to dispatch. Every input sink takes it by value, and it
/// cannot be cloned.
pub(crate) struct Permit {
    scope: CallScope,
    /// Set by `reserve`: the scope's deadline is then only the latest start.
    reserved: bool,
    text: Option<String>,
    target: Target,
}

/// A committed dispatch.
pub(crate) struct Dispatch {
    permit: Permit,
    /// Whether a step that can send input has run.
    started: AtomicBool,
}

/// What a sink did with its permit.
pub(crate) enum Attempt<T> {
    Sent(T),
    /// Provably nothing was sent, so another route may use the permit.
    Unsent(Permit),
    /// Refused, or failed when input may have been sent. No other route may
    /// repeat it.
    Failed(String),
}

/// Why a call may not send, or may not send more.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Stopped {
    reason: StopReason,
    sent: Sent,
}

/// What the call had sent when it stopped.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Sent {
    Nothing,
    /// Some of its input, perhaps.
    Partly,
    /// A change that its application has not answered.
    Unanswered,
}

#[derive(Debug, PartialEq, Eq)]
enum StopReason {
    Cancelled,
    Deadline,
    Target(String),
}

impl fmt::Display for Stopped {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let seconds = INPUT_CALL_TIMEOUT.as_secs();
        let what = match &self.reason {
            StopReason::Target(message) if self.sent == Sent::Nothing => {
                return write!(f, "{message} No input was sent.")
            }
            StopReason::Target(message) => {
                return write!(
                    f,
                    "{message} The shortcut was not sent, only its modifiers."
                )
            }
            StopReason::Cancelled if self.sent == Sent::Nothing => {
                return f.write_str(INPUT_CANCELLED)
            }
            StopReason::Cancelled => "was cancelled".to_string(),
            StopReason::Deadline if self.sent == Sent::Nothing => {
                format!("reached, or came too close to, its {seconds}-second deadline")
            }
            StopReason::Deadline => format!("reached its {seconds}-second deadline"),
        };
        match self.sent {
            Sent::Nothing => write!(f, "The call {what} before dispatch. No input was sent."),
            Sent::Partly => write!(
                f,
                "The call {what} after its input started; input may be partial, inspect before retrying."
            ),
            Sent::Unanswered => write!(
                f,
                "The call {what} before the application answered. {CHANGE_MAY_STILL_APPLY}"
            ),
        }
    }
}

impl std::error::Error for Stopped {}

impl Stopped {
    /// Refuse a call that has sent nothing yet. `message` is a sentence.
    pub(crate) fn refused(message: &str) -> Self {
        Self {
            reason: StopReason::Target(message.to_string()),
            sent: Sent::Nothing,
        }
    }
}

impl From<Stopped> for String {
    fn from(stopped: Stopped) -> Self {
        stopped.to_string()
    }
}

impl CallScope {
    /// Cancel the scope when the guard drops. Only the outermost handler of a
    /// call may hold it: it cancels every clone.
    pub(crate) fn cancel_on_drop(&self) -> DropGuard {
        self.cancel.clone().drop_guard()
    }

    pub(crate) fn deadline(&self) -> Instant {
        self.deadline
    }

    /// The accessibility edits that this call must take into account.
    pub(crate) fn edits(&self) -> &CallEdits {
        &self.edits
    }

    fn check_as(&self, sent: Sent) -> Result<(), Stopped> {
        let reason = if self.cancel.is_cancelled() || self.stop.is_cancelled() {
            StopReason::Cancelled
        } else if Instant::now() >= self.deadline {
            StopReason::Deadline
        } else {
            return Ok(());
        };
        Err(Stopped { reason, sent })
    }

    /// Whether the call may still start its input.
    pub(crate) fn check(&self) -> Result<(), Stopped> {
        self.check_as(Sent::Nothing)
    }

    async fn cancelled(&self) {
        tokio::select! {
            () = self.cancel.cancelled() => {}
            () = self.stop.cancelled() => {}
        }
    }

    /// Do work that comes before any input, unless the call stops first. The
    /// work is dropped then.
    pub(crate) async fn run<T>(&self, work: impl Future<Output = T>) -> Result<T, Stopped> {
        self.check()?;
        let reason = tokio::select! {
            biased;
            () = self.cancelled() => StopReason::Cancelled,
            () = sleep_until(self.deadline) => StopReason::Deadline,
            done = work => return Ok(done),
        };
        Err(Stopped {
            reason,
            sent: Sent::Nothing,
        })
    }

    /// Apply the `type_text` limits. Call every `admit_*` before a lock, focus
    /// change, or consent.
    pub(crate) fn admit_text(&self, text: &str) -> Result<Admission, String> {
        if text.len() > TYPE_TEXT_MAX_BYTES || text.chars().count() > TYPE_TEXT_MAX_CHARS {
            return Err(format!("text exceeds the {TYPE_TEXT_MAX_CHARS}-character / {TYPE_TEXT_MAX_BYTES}-byte limit; send smaller requests"));
        }
        Ok(Admission {
            text: Some(text.to_string()),
        })
    }

    /// Apply the `set_value` limits. The value replaces the old one in one
    /// accessibility call, so only its size is bounded. zbus would send a null
    /// character unchecked. dbus-daemon then drops the connection, which looks
    /// as if the application had got the edit and not answered.
    pub(crate) fn admit_value(&self, value: &str) -> Result<Admission, String> {
        if value.len() > SET_VALUE_MAX_BYTES {
            return Err(format!(
                "value exceeds the {SET_VALUE_MAX_BYTES}-byte limit. No input was sent."
            ));
        }
        if value.contains('\0') {
            return Err(NULL_IN_VALUE.to_string());
        }
        Ok(Admission {
            text: Some(value.to_string()),
        })
    }

    /// Admit input that carries no text: keys, pointer input, or an action.
    pub(crate) fn admit_action(&self) -> Admission {
        Admission { text: None }
    }

    pub(crate) fn permit(&self, admission: Admission, target: Target) -> Permit {
        Permit {
            scope: self.clone(),
            reserved: false,
            text: admission.text,
            target,
        }
    }
}

impl Target {
    /// `check` says why the target can no longer take the input.
    pub(crate) fn checked<F>(check: impl Fn() -> F + Send + Sync + 'static) -> Self
    where
        F: Future<Output = Result<(), String>> + Send + 'static,
    {
        Self::Checked(Arc::new(move || Box::pin(check())))
    }
}

impl Permit {
    /// The admitted text; empty for input that carries none.
    pub(crate) fn text(&self) -> &str {
        self.text.as_deref().unwrap_or_default()
    }

    /// Whether the call may still start its input, without the target check.
    pub(crate) fn check(&self) -> Result<(), Stopped> {
        self.scope.check()
    }

    /// The call's scope, for work that comes before or after the input.
    pub(crate) fn scope(&self) -> CallScope {
        self.scope.clone()
    }

    /// Refuse to start in the last `time` before the deadline, for input that
    /// needs that long after it was sent. Once such input has started,
    /// [`Dispatch::check_deadline`] lets it finish.
    pub(crate) fn reserve(mut self, time: Duration) -> Self {
        let deadline = self.scope.deadline.checked_sub(time);
        self.scope.deadline = deadline.unwrap_or_else(Instant::now);
        self.reserved = true;
        self
    }

    /// Replace the target, for a route that had to focus it again.
    pub(crate) fn with_target(self, target: Target) -> Self {
        Self { target, ..self }
    }

    /// Add a check that runs at commit, after the target's own.
    pub(crate) fn with_last_check<F>(self, check: impl Fn() -> F + Send + Sync + 'static) -> Self
    where
        F: Future<Output = Result<(), String>> + Send + 'static,
    {
        let check = Arc::new(check);
        let target = match self.target.clone() {
            Target::Unnamed => Target::checked(move || check()),
            Target::Checked(first) => Target::checked(move || {
                let (first, check) = (first(), Arc::clone(&check));
                async move {
                    first.await?;
                    check().await
                }
            }),
        };
        self.with_target(target)
    }

    /// Commit to the dispatch, or say why the input must not be sent. Call it
    /// after every other wait and check, right before the first irreversible
    /// write.
    pub(crate) async fn commit(self) -> Result<Dispatch, Stopped> {
        self.check()?;
        if let Target::Checked(check) = &self.target {
            self.scope.run(check()).await?.map_err(|message| Stopped {
                reason: StopReason::Target(message),
                sent: Sent::Nothing,
            })?;
            self.check()?;
        }
        if let Some(text) = &self.text {
            let mut account = self.scope.account.lock().unwrap();
            account.calls += 1;
            account.chars += text.chars().count();
            account.bytes += text.len();
        }
        Ok(Dispatch {
            permit: self,
            started: AtomicBool::new(false),
        })
    }
}

impl Dispatch {
    pub(crate) fn text(&self) -> &str {
        self.permit.text()
    }

    /// Whether the sink may run its next step, for one that can wait between
    /// its commit and its first write.
    pub(crate) fn check_step(&self) -> Result<(), Stopped> {
        self.permit
            .scope
            .check_as(if self.started.load(Ordering::Relaxed) {
                Sent::Partly
            } else {
                Sent::Nothing
            })
    }

    /// Record that a step ran, so input may have been sent.
    pub(crate) fn step_ran(&self) {
        self.started.store(true, Ordering::Relaxed);
    }

    /// Whether the sink may send more. Call it between steps, where no key or
    /// button is held or where stopping releases it.
    pub(crate) fn checkpoint(&self) -> Result<(), Stopped> {
        self.permit.scope.check_as(Sent::Partly)
    }

    /// Whether the deadline still allows more input. For a sink that completes
    /// a step also after a cancellation. A deadline never cuts input that
    /// reserved its time.
    pub(crate) fn check_deadline(&self) -> Result<(), Stopped> {
        if self.permit.reserved || Instant::now() < self.permit.scope.deadline {
            return Ok(());
        }
        Err(Stopped {
            reason: StopReason::Deadline,
            sent: Sent::Partly,
        })
    }

    /// Check the target again between a shortcut's modifiers and its key. The
    /// deadline does not cut this, so `limit` bounds it.
    pub(crate) async fn recheck_target(&self, limit: Duration) -> Result<(), Stopped> {
        let Target::Checked(check) = &self.permit.target else {
            return Ok(());
        };
        let checked = tokio::time::timeout(limit, check()).await;
        checked
            .unwrap_or_else(|_| Err("The target could not be checked again in time.".to_string()))
            .map_err(|message| Stopped {
                reason: StopReason::Target(message),
                sent: Sent::Partly,
            })
    }

    /// Wait for the application's answer to a change, unless the call stops
    /// first. The application may still apply the change after that, so send it
    /// through [`CallEdits::send`], which goes on listening.
    pub(crate) async fn answer<T>(&self, answer: impl Future<Output = T>) -> Result<T, Stopped> {
        let scope = &self.permit.scope;
        let reason = tokio::select! {
            biased;
            answered = answer => return Ok(answered),
            () = scope.cancelled() => StopReason::Cancelled,
            () = sleep_until(scope.deadline) => StopReason::Deadline,
        };
        Err(Stopped {
            reason,
            sent: Sent::Unanswered,
        })
    }

    /// Completes when the call is cancelled or the server stops.
    pub(crate) async fn cancelled(&self) {
        self.permit.scope.cancelled().await;
    }

    /// `preferred`, or the time to the deadline if that is less.
    pub(crate) fn cap(&self, preferred: Duration) -> Duration {
        preferred.min(
            self.permit
                .scope
                .deadline
                .saturating_duration_since(Instant::now()),
        )
    }

    /// The call's scope, for a cleanup task that must finish before exit.
    pub(crate) fn scope(&self) -> CallScope {
        self.permit.scope.clone()
    }

    /// Take the permit back. Only for a sink that proved it sent nothing.
    pub(crate) fn unsent(self) -> Permit {
        if let Some(text) = &self.permit.text {
            let mut account = self.permit.scope.account.lock().unwrap();
            account.calls -= 1;
            account.chars -= text.chars().count();
            account.bytes -= text.len();
        }
        self.permit
    }
}

/// Lets tests drive sinks with their own cancellation.
#[cfg(test)]
pub(crate) mod testing {
    use super::*;
    use std::future::poll_fn;

    pub(crate) fn scope() -> CallScope {
        InputCalls::default().begin(&CancellationToken::new())
    }

    pub(crate) fn permit() -> Permit {
        let scope = scope();
        scope.permit(scope.admit_action(), Target::Unnamed)
    }

    pub(crate) fn expire(scope: &mut CallScope) {
        expire_in(scope, Duration::ZERO);
    }

    /// Let the deadline of a call pass this long after its commit.
    pub(crate) fn expire_dispatch_in(dispatch: &mut Dispatch, time: Duration) {
        expire_in(&mut dispatch.permit.scope, time);
    }

    pub(crate) fn expire_in(scope: &mut CallScope, time: Duration) {
        scope.deadline = Instant::now() + time;
    }

    /// Run `sink` with a real permit whose scope is cancelled as soon as
    /// `is_cancelled` says so, checked before each poll.
    pub(crate) async fn with_permit<Fut: Future>(
        text: &str,
        is_cancelled: impl Fn() -> bool,
        sink: impl FnOnce(Permit) -> Fut,
    ) -> Fut::Output {
        let scope = scope();
        let permit = scope.permit(scope.admit_text(text).unwrap(), Target::Unnamed);
        let mut sink = std::pin::pin!(sink(permit));
        poll_fn(|context| {
            if is_cancelled() {
                scope.cancel.cancel();
            }
            sink.as_mut().poll(context)
        })
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn account(scope: &CallScope) -> TextAccount {
        *scope.account.lock().unwrap()
    }

    fn text_permit(scope: &CallScope, text: &str) -> Permit {
        scope.permit(scope.admit_text(text).unwrap(), Target::Unnamed)
    }

    fn reason(result: Result<Dispatch, Stopped>) -> Stopped {
        result.err().expect("the commit must be refused")
    }

    #[tokio::test]
    async fn the_last_check_runs_after_the_target_check_and_without_a_target() {
        let scope = testing::scope();
        let calls = Arc::new(Mutex::new(Vec::new()));
        let check = |name: &'static str, result: Result<(), &'static str>| {
            let calls = Arc::clone(&calls);
            move || {
                let calls = Arc::clone(&calls);
                async move {
                    calls.lock().unwrap().push(name);
                    result.map_err(str::to_string)
                }
            }
        };
        let lost = || Target::checked(check("target", Err("Lost.")));
        let kept = || Target::checked(check("target", Ok(())));
        for (target, last, ran, refusal) in [
            (Target::Unnamed, Ok(()), vec!["last"], None),
            (
                Target::Unnamed,
                Err("Changed."),
                vec!["last"],
                Some("Changed."),
            ),
            (kept(), Ok(()), vec!["target", "last"], None),
            (
                kept(),
                Err("Changed."),
                vec!["target", "last"],
                Some("Changed."),
            ),
            (lost(), Ok(()), vec!["target"], Some("Lost.")),
        ] {
            let permit = scope.permit(scope.admit_action(), target);
            let result = permit.with_last_check(check("last", last)).commit().await;
            assert_eq!(std::mem::take(&mut *calls.lock().unwrap()), ran);
            assert_eq!(
                result.err().map(String::from),
                refusal.map(|message| format!("{message} No input was sent."))
            );
        }
    }

    #[tokio::test]
    async fn limits_count_characters_and_bytes() {
        let scope = testing::scope();
        for text in ["", &"x".repeat(1000), &"🦀".repeat(1000)] {
            assert!(scope.admit_text(text).is_ok());
        }
        for text in ["x".repeat(1001), "é".repeat(1001)] {
            let message = scope.admit_text(&text).err().unwrap();
            assert_eq!(
                message,
                "text exceeds the 1000-character / 4000-byte limit; send smaller requests"
            );
        }
        assert_eq!(account(&scope), TextAccount::default());
    }

    #[tokio::test]
    async fn a_value_is_bounded_in_bytes_not_characters() {
        let scope = testing::scope();
        assert!(scope.admit_value(&"x".repeat(64 * 1024)).is_ok());
        assert!(scope.admit_value(&"é".repeat(32 * 1024)).is_ok());
        for value in ["x".repeat(64 * 1024 + 1), "é".repeat(32 * 1024 + 1)] {
            let message = scope.admit_value(&value).err().unwrap();
            assert!(message.contains("65536-byte limit"), "{message}");
        }
    }

    #[tokio::test]
    async fn the_request_cancels_the_scope_but_not_the_reverse() {
        let calls = InputCalls::default();
        let request = CancellationToken::new();
        let scope = calls.begin(&request);
        drop(scope.cancel_on_drop());
        assert!(scope.check().is_err());
        assert!(!request.is_cancelled());

        let scope = calls.begin(&request);
        let step = scope.clone();
        assert!(step.check().is_ok());
        request.cancel();
        assert!(scope.check().is_err() && step.check().is_err());
    }

    #[tokio::test]
    async fn stopping_the_server_cancels_running_and_later_calls() {
        let calls = InputCalls::default();
        let running = calls.begin(&CancellationToken::new());
        assert!(running.check().is_ok());
        calls.stop_token().cancel();
        let later = calls.begin(&CancellationToken::new());
        for scope in [running, later] {
            let error = scope.check().unwrap_err();
            assert_eq!(error.to_string(), INPUT_CANCELLED);
        }
    }

    #[tokio::test]
    async fn the_server_is_idle_once_the_last_scope_clone_drops() {
        let calls = InputCalls::default();
        assert!(calls.wait_idle(Duration::ZERO).await);
        let scope = calls.begin(&CancellationToken::new());
        let dispatch = text_permit(&scope, "text").commit().await.unwrap();
        let cleanup = dispatch.scope();
        drop((scope, dispatch));
        assert!(!calls.wait_idle(Duration::from_millis(10)).await);
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(20)).await;
            drop(cleanup);
        });
        assert!(calls.wait_idle(Duration::from_secs(5)).await);
    }

    #[tokio::test]
    async fn a_cancelled_or_expired_permit_commits_nothing() {
        let request = CancellationToken::new();
        let scope = InputCalls::default().begin(&request);
        let permit = text_permit(&scope, "text");
        request.cancel();
        assert_eq!(reason(permit.commit().await).to_string(), INPUT_CANCELLED);
        assert_eq!(account(&scope), TextAccount::default());

        let mut scope = testing::scope();
        testing::expire(&mut scope);
        let message = reason(text_permit(&scope, "text").commit().await).to_string();
        assert!(message
            .contains("reached, or came too close to, its 60-second deadline before dispatch"));
        assert!(message.ends_with("No input was sent."), "{message}");
        assert_eq!(account(&scope), TextAccount::default());
    }

    #[tokio::test]
    async fn a_target_that_changed_refuses_the_commit() {
        let scope = testing::scope();
        let checks = Arc::new(AtomicUsize::new(0));
        let seen = Arc::clone(&checks);
        let target = Target::checked(move || {
            // The first check passes and the second fails.
            let first = seen.fetch_add(1, Ordering::SeqCst) == 0;
            async move { first.then_some(()).ok_or("The window changed.".to_string()) }
        });
        let permit = scope.permit(scope.admit_text("text").unwrap(), target);
        let dispatch = permit.commit().await.unwrap();
        // A permit that comes back is checked again.
        let error = reason(dispatch.unsent().commit().await);
        assert_eq!(error.to_string(), "The window changed. No input was sent.");
        assert_eq!(checks.load(Ordering::SeqCst), 2);
        assert_eq!(account(&scope), TextAccount::default());
    }

    #[tokio::test]
    async fn cancellation_ends_a_target_check_that_hangs() {
        let request = CancellationToken::new();
        let scope = InputCalls::default().begin(&request);
        let target = Target::checked(std::future::pending);
        let permit = scope.permit(scope.admit_action(), target);
        let mut commit = std::pin::pin!(permit.commit());
        assert!(futures_util::poll!(commit.as_mut()).is_pending());
        request.cancel();
        assert_eq!(reason(commit.await).to_string(), INPUT_CANCELLED);
    }

    #[tokio::test]
    async fn a_dispatch_still_observes_cancellation_and_the_deadline() {
        let request = CancellationToken::new();
        let scope = InputCalls::default().begin(&request);
        let mut dispatch = text_permit(&scope, "text").commit().await.unwrap();
        assert_eq!(dispatch.text(), "text");
        assert!(dispatch.checkpoint().is_ok());
        assert_eq!(dispatch.cap(Duration::from_secs(1)), Duration::from_secs(1));
        assert!(dispatch.cap(Duration::MAX) <= INPUT_CALL_TIMEOUT);
        testing::expire(&mut dispatch.permit.scope);
        assert_eq!(dispatch.cap(Duration::MAX), Duration::ZERO);
        let message = dispatch.checkpoint().unwrap_err().to_string();
        assert!(message.contains("deadline after its input started"));
        request.cancel();
        let message = dispatch.checkpoint().unwrap_err().to_string();
        assert!(message.contains("may be partial"), "{message}");
        assert_eq!(
            dispatch.check_step().unwrap_err().to_string(),
            INPUT_CANCELLED
        );
        dispatch.step_ran();
        let message = dispatch.check_step().unwrap_err().to_string();
        assert!(message.contains("may be partial"), "{message}");
    }

    #[tokio::test]
    async fn a_reserve_refuses_only_input_that_would_start_too_late() {
        let mut scope = testing::scope();
        scope.deadline = Instant::now() + Duration::from_secs(5);
        let late = text_permit(&scope, "x").reserve(Duration::from_secs(6));
        let message = reason(late.commit().await).to_string();
        assert!(message.contains("before dispatch. No input was sent."));
        let early = text_permit(&scope, "x").reserve(Duration::from_secs(4));
        assert!(early.commit().await.is_ok());
        assert!(scope.check().is_ok(), "the call keeps its own deadline");
    }

    #[tokio::test]
    async fn a_deadline_cuts_started_input_only_if_it_reserved_no_time() {
        let scope = testing::scope();
        let paste = text_permit(&scope, "x").reserve(Duration::from_secs(5));
        let mut paste = paste.commit().await.unwrap();
        let mut chord = testing::permit().commit().await.unwrap();
        for dispatch in [&mut paste, &mut chord] {
            assert!(dispatch.check_deadline().is_ok());
            testing::expire(&mut dispatch.permit.scope);
        }
        assert!(paste.check_deadline().is_ok());
        let message = chord.check_deadline().unwrap_err().to_string();
        assert!(message.contains("deadline after its input started"));
        // A paste that proved it sent nothing must still start in time.
        let message = reason(paste.unsent().commit().await).to_string();
        assert!(message.ends_with("before dispatch. No input was sent."));
    }

    #[tokio::test]
    async fn an_answer_is_awaited_until_the_call_stops() {
        let dispatch = testing::permit().commit().await.unwrap();
        assert_eq!(dispatch.answer(async { 7 }).await, Ok(7));
        let mut late = testing::permit().commit().await.unwrap();
        testing::expire(&mut late.permit.scope);
        dispatch.permit.scope.cancel.cancel();
        for (dispatch, why) in [(dispatch, "was cancelled"), (late, "60-second deadline")] {
            let stopped = dispatch.answer(std::future::pending::<()>()).await;
            let message = stopped.unwrap_err().to_string();
            assert!(message.contains(why), "{message}");
            assert!(message.contains("may still be applied later; inspect"));
        }
    }

    #[tokio::test]
    async fn one_scope_accounts_for_text_across_tasks() {
        let scope = testing::scope();
        for text in ["é🦀", "abc"] {
            let step = scope.clone();
            tokio::spawn(async move { text_permit(&step, text).commit().await.is_ok() })
                .await
                .unwrap();
        }
        assert_eq!(
            account(&scope),
            TextAccount {
                calls: 2,
                chars: 5,
                bytes: 9
            }
        );
    }
}
