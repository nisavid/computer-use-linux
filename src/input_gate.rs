//! The gate between a tool call and the sinks that send its input.
//!
//! A [`CallScope`] carries one call's cancellation, deadline, and text account.
//! [`CallScope::admit_text`] applies the text limits before anything waits or
//! changes. [`CallScope::permit`] turns that admission into one [`Permit`] for
//! the route's sink, and [`Permit::commit`] is the sink's last step before its
//! first irreversible write.
//!
//! Only `type_text` uses the gate so far. `tests/input_sinks.rs` lists the
//! functions that name a known sink or a known ungated helper, and says which
//! of them are not gated yet.

use std::{
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::time::Instant;
use tokio_util::sync::{CancellationToken, DropGuard};

pub(crate) const TYPE_TEXT_MAX_CHARS: usize = 1000;
pub(crate) const TYPE_TEXT_MAX_BYTES: usize = 4000;
pub(crate) const TYPE_TEXT_TIMEOUT: Duration = Duration::from_secs(60);
pub(crate) const TEXT_INPUT_CANCELLED: &str = "Text input cancelled before dispatch.";

/// One tool call's cancellation, deadline, and text account.
///
/// Clones share the cancellation and the account, so one scope can go to the
/// steps of a call, a spawned task, or a blocking closure. Pass it explicitly:
/// a task-local does not cross `tokio::spawn` or `spawn_blocking`.
#[derive(Clone)]
pub(crate) struct CallScope {
    cancel: CancellationToken,
    deadline: Option<Instant>,
    account: Arc<Mutex<TextAccount>>,
}

/// Text handed to sinks. It counts what was committed, not what landed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct TextAccount {
    calls: usize,
    chars: usize,
    bytes: usize,
}

/// The size of text that passed the limits. It can become at most one permit.
pub(crate) struct TextAdmission {
    chars: usize,
    bytes: usize,
}

/// A one-shot right to dispatch. Each `type_text` route's sink takes it by value,
/// and it cannot be cloned. It carries the admitted text's size, not the text:
/// the caller must pass the sink the same text that it admitted.
pub(crate) struct Permit {
    scope: CallScope,
    text: TextAdmission,
}

/// A committed dispatch, for sinks that can still stop between steps.
pub(crate) struct Dispatch {
    scope: CallScope,
}

impl CallScope {
    /// `request` is one source of cancellation. The scope has its own token, so
    /// other sources can cancel it without cancelling the request.
    ///
    /// rmcp also cancels the request token after a normal response. Cleanup
    /// that can outlive the response must not depend on this scope.
    pub(crate) fn new(request: &CancellationToken) -> Self {
        Self {
            cancel: request.child_token(),
            deadline: None,
            account: Arc::default(),
        }
    }

    /// Cancel the scope when the guard drops. Only the outermost handler of a
    /// call may hold it: it cancels every clone.
    pub(crate) fn cancel_on_drop(&self) -> DropGuard {
        self.cancel.clone().drop_guard()
    }

    pub(crate) fn is_cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }

    /// Bound this scope by `limit` from now, or by a deadline it already has if
    /// that is sooner. The caller enforces the returned deadline.
    pub(crate) fn start_deadline(&mut self, limit: Duration) -> Instant {
        let limit = Instant::now() + limit;
        let deadline = self.deadline.map_or(limit, |outer| outer.min(limit));
        self.deadline = Some(deadline);
        deadline
    }

    /// Apply the text limits. Call it before a lock, focus change, or consent.
    pub(crate) fn admit_text(&self, text: &str) -> Result<TextAdmission, String> {
        let (chars, bytes) = (text.chars().count(), text.len());
        if bytes > TYPE_TEXT_MAX_BYTES || chars > TYPE_TEXT_MAX_CHARS {
            return Err(format!("text exceeds the {TYPE_TEXT_MAX_CHARS}-character / {TYPE_TEXT_MAX_BYTES}-byte limit; send smaller requests"));
        }
        Ok(TextAdmission { chars, bytes })
    }

    pub(crate) fn permit(&self, text: TextAdmission) -> Permit {
        Permit {
            scope: self.clone(),
            text,
        }
    }
}

impl Permit {
    pub(crate) fn is_cancelled(&self) -> bool {
        self.scope.is_cancelled()
    }

    /// Commit to the dispatch, or return `None` if the call was cancelled. Call
    /// it after every wait and check, right before the first irreversible write.
    #[must_use = "None means the text must not be sent"]
    pub(crate) fn commit(self) -> Option<Dispatch> {
        if self.is_cancelled() {
            return None;
        }
        let mut account = self.scope.account.lock().unwrap();
        account.calls += 1;
        account.chars += self.text.chars;
        account.bytes += self.text.bytes;
        drop(account);
        Some(Dispatch { scope: self.scope })
    }
}

impl Dispatch {
    pub(crate) fn is_cancelled(&self) -> bool {
        self.scope.is_cancelled()
    }
}

/// Lets tests that predate the gate drive its sinks with their own closures.
#[cfg(test)]
pub(crate) mod testing {
    use super::*;
    use std::future::{poll_fn, Future};

    /// Run `sink` with a real permit whose scope is cancelled as soon as
    /// `is_cancelled` says so, checked before each poll.
    pub(crate) async fn with_permit<Fut: Future>(
        text: &str,
        is_cancelled: impl Fn() -> bool,
        sink: impl FnOnce(Permit) -> Fut,
    ) -> Fut::Output {
        let scope = CallScope::new(&CancellationToken::new());
        let permit = scope.permit(scope.admit_text(text).unwrap());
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

    fn account(scope: &CallScope) -> TextAccount {
        *scope.account.lock().unwrap()
    }

    #[test]
    fn limits_count_characters_and_bytes() {
        let scope = CallScope::new(&CancellationToken::new());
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

    #[test]
    fn the_request_cancels_the_scope_but_not_the_reverse() {
        let request = CancellationToken::new();
        let scope = CallScope::new(&request);
        drop(scope.cancel_on_drop());
        assert!(scope.is_cancelled());
        assert!(!request.is_cancelled());

        let scope = CallScope::new(&request);
        let step = scope.clone();
        assert!(!step.is_cancelled());
        request.cancel();
        assert!(scope.is_cancelled() && step.is_cancelled());
    }

    #[test]
    fn a_cancelled_permit_commits_nothing() {
        let request = CancellationToken::new();
        let scope = CallScope::new(&request);
        let permit = scope.permit(scope.admit_text("text").unwrap());
        request.cancel();
        assert!(permit.is_cancelled());
        assert!(permit.commit().is_none());
        assert_eq!(account(&scope), TextAccount::default());
    }

    #[test]
    fn a_dispatch_still_observes_cancellation() {
        let request = CancellationToken::new();
        let scope = CallScope::new(&request);
        let dispatch = scope
            .permit(scope.admit_text("text").unwrap())
            .commit()
            .unwrap();
        assert!(!dispatch.is_cancelled());
        request.cancel();
        assert!(dispatch.is_cancelled());
    }

    #[tokio::test]
    async fn an_outer_deadline_bounds_a_nested_one() {
        let mut outer = CallScope::new(&CancellationToken::new());
        let deadline = outer.start_deadline(Duration::from_secs(1));
        assert_eq!(
            outer.clone().start_deadline(Duration::from_secs(60)),
            deadline
        );
        assert!(outer.clone().start_deadline(Duration::ZERO) < deadline);
    }

    #[tokio::test]
    async fn one_scope_accounts_for_text_across_tasks_and_blocking_closures() {
        let scope = CallScope::new(&CancellationToken::new());
        let step = scope.clone();
        tokio::spawn(async move {
            let text = step.admit_text("é🦀").unwrap();
            assert!(step.permit(text).commit().is_some());
        })
        .await
        .unwrap();
        let step = scope.clone();
        tokio::task::spawn_blocking(move || {
            let text = step.admit_text("abc").unwrap();
            assert!(step.permit(text).commit().is_some());
        })
        .await
        .unwrap();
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
