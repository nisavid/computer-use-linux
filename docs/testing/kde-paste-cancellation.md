# Check KDE literal paste

This fixture drives the built `computer-use-linux mcp` executable over stdio
against private fake RemoteDesktop and Klipper services. It first establishes
one uncancelled paste and clipboard restoration. The fake keyboard resolves
keycodes through a Programmer Dvorak model, where the QWERTY V position
produces `k`, and keysyms as sent; only a held Control with `v` pastes. The
control therefore passes only when the paste shortcut is sent as the
`Control_L` and `v` keysyms. The fixture then runs the selected case with
fresh fake services. The services record keyboard notifications, clipboard
changes, and effects on a synthetic field.

Set `KDE_PASTE_CASE` to select one case per invocation. Each invocation
creates a fresh evidence directory.

- `cancel-prepared` is the default. Fake Klipper accepts the text and holds
  the write reply.
- `cancel-read` holds the initial clipboard-read reply until after cancellation.
  The clipboard must remain untouched, with no clipboard write.
- `cancel-start-success` holds the portal `Start` response and releases a
  keyboard grant after cancellation.
- `cancel-start-denied` releases a denial after cancellation. A subsequent
  Escape can obtain a new portal session.
- `cancel-dispatched` accepts the first Control keysym press and holds its
  reply. The client queues Escape while that reply remains held.
- `paste-reply-timeout` applies the V press to the synthetic field and
  withholds its reply. The service continues to answer key releases. V's release
  comes twice in every case that delays or withholds the reply to its press,
  because the first one, sent after 200 milliseconds, may have overtaken the press.
- `clipboard-changed` replaces the clipboard with external text when the V
  key is released, before restoration.
- `read-error` fails the initial clipboard read.
- `write-error` stores the prepared text and then fails the write reply, so
  the write took effect although it reported an error.
- `slow-cleanup-read` fails the prepared write's reply as `write-error` does,
  then answers cleanup's clipboard read after 2.2 seconds and applies the
  restoring write after 1.5 more. Together they exceed one 3-second bound,
  but each fits its own.
- `start-denied` denies the first portal `Start`; the follow-up Escape
  obtains a new session.
- `empty-text` types empty text while fake Klipper ignores empty writes, so
  a paste chord would insert the previous clipboard.
- `start-hangs` cancels the call while its portal `Start` is never answered,
  with Escape queued behind it. `start-hangs-eof` closes stdin instead.
- `exit-eof`, `exit-sigterm`, and `exit-eof-sigterm` end the server right after
  the paste chord. `exit-eof-late-sigterm` slows the restoration and sends
  SIGTERM at least 5.3 seconds after closing stdin, when only cleanup is still
  running. `exit-second-signal` sends SIGTERM twice, the first while the portal
  withholds the reply to the V press. The server then releases Control about a
  second later, before its own 3-second limit on the reply. That release shows
  that it handled the first signal, and only then does the fixture send the
  second, because two pending SIGTERMs would count as one. In
  `exit-eof-sigterm`, `exit-eof-late-sigterm`, and `exit-second-signal`, fake
  Klipper holds a reply that the cleanup waits for until the last signal was
  sent, so that the cleanup cannot end first.
  `exit-restore-fails` fails the clipboard read that precedes restoration. It and
  `exit-second-signal` also run with the suffix `-closed-stderr`, where the
  server's stderr is a pipe whose read end is closed.
- `key-reply-withheld` never answers the press of a `press_key` call and closes
  stdin once the key was released, while the call still waits for that reply.
- `late-refused` answers `Start` so late that a paste could not settle before
  the 60-second deadline. `late-sent` answers it a little earlier and delays
  each key reply by 2.7 seconds. The first reply then arrives after the latest
  time at which a paste may start, and the deadline passes while Control is
  held. These two take over a minute each.

Use a fresh private evidence directory. Set `CANDIDATE_BINARY` to the
absolute path of the admitted build to check. The command below assumes a
merged `/usr` Linux layout with Python D-Bus, PyGObject, GLib, `dbus-daemon`,
and Bubblewrap. The namespace operation must succeed before the server
launches.

```sh
binary=$(realpath "$CANDIDATE_BINARY")
fixture=$(realpath scripts/kde_paste_cancellation_test.py)
evidence=$(mktemp -d "${TMPDIR:-/tmp}/cul-paste-evidence.XXXXXXXX")
fixture_case=${KDE_PASTE_CASE:-cancel-prepared}

printf 'root:x:0:0:fixture:/tmp:/bin/sh\n' > "$evidence/passwd"
printf 'root:x:0:\n' > "$evidence/group"
git rev-parse HEAD > "$evidence/source-commit"
printf '%s\n' "$fixture_case" > "$evidence/scenario"
sha256sum "$binary" "$fixture" docs/testing/kde-paste-cancellation.md \
  > "$evidence/SHA256SUMS"

# Preserve the host's /lib64 mapping when present. Some merged-/usr hosts
# omit it; others have a directory instead of a symlink.
set --
if test -L /lib64; then
  set -- --symlink "$(readlink /lib64)" /lib64
elif test -d /lib64; then
  set -- --ro-bind /lib64 /lib64
fi

timeout --kill-after=3s 100s /usr/bin/bwrap \
  --unshare-user --uid 0 --gid 0 --unshare-pid --unshare-net --unshare-ipc \
  --die-with-parent --new-session --clearenv \
  --ro-bind /usr /usr --symlink usr/bin /bin \
  --symlink usr/lib /lib "$@" \
  --proc /proc --dev /dev --tmpfs /tmp --dir /run --dir /etc \
  --ro-bind "$evidence/passwd" /etc/passwd \
  --ro-bind "$evidence/group" /etc/group \
  --ro-bind "$binary" /cul --ro-bind "$fixture" /fixture.py \
  --bind "$evidence" /evidence --chdir /tmp \
  /usr/bin/python3 -I -B /fixture.py /cul /evidence \
  "$(readlink /proc/self/ns/mnt)" "$(readlink /proc/self/ns/pid)" \
  "$(readlink /proc/self/ns/net)" "$fixture_case" \
  > "$evidence/stdout" 2> "$evidence/stderr"
result=$?
printf '%s\n' "$result" > "$evidence/exit"
printf '%s\n' "$evidence"
(exit "$result")
```

Record the exact invocation and reviewed source identity with the evidence.
The runner checks the mount, PID, and network namespace identities, empty
runtime directory, absent display and input endpoints, and the command deny
shims before launching MCP. The child uses explicit synthetic session
variables and a private D-Bus configuration without service activation.
Inspect the recorded namespace identities, fake service owners, preflight
denials, and server denials. A shim hit on ydotool, xdotool, or wtype is a
fixture failure.

In each cancellation case, the fake service records the selected barrier
and holds the reply or signal. The client sends `notifications/cancelled`
for the original numeric request ID, then sends `ping` on the same stream.
The pinned rmcp 3.12.0 stdio reader processes one newline-delimited message
at a time, and its [service loop](https://github.com/modelcontextprotocol/rust-sdk/blob/e81f92432dd8411ee5f021707e998c4a08e68b12/crates/rmcp/src/service.rs#L1700-L1728)
applies cancellation before handling the next message. A successful pong while the reply remains held establishes
the ordering for this version. The transport drops a cancelled request’s
response, so the fixture observes cleanup and serialization through the service
trace and subsequent input request. Recheck these properties if the MCP
dependency or transport changes.

For the cases that cancel before dispatch, exit `1` with
`cancelled_type_text_dispatched_keyboard` identifies keyboard dispatch after
ordered cancellation. It requires a passing uncancelled control, a witnessed
barrier, the original clipboard, and a successful follow-up Escape on the
same connection. Exit `0` requires zero keyboard notifications for the
cancelled request, an unchanged synthetic field, the original clipboard,
no held keys, and the successful follow-up.

For `cancel-dispatched`, exit `0` requires one complete chord with reverse
key release, a single prepared write and restoration, and the queued Escape
after restoration. The exact keyboard sequence rules out a second paste
attempt in this fixture.

For `paste-reply-timeout`, exit `0` requires one synthetic paste, the
original `NotifyKeyboardKeysym` timeout plus a warning that paste input may
have landed,
reverse key releases, clipboard restoration, and a successful follow-up
Escape. Exit `1` with `applied_paste_error_omitted_uncertainty` means the
effect and cleanup were observed but the result omitted the warning.

For `clipboard-changed`, exit `0` requires the paste, a single prepared
write, and the external text still on the clipboard afterwards. Exit `1`
with `external_clipboard_change_overwritten` means restoration replaced the
external change.

The refusal cases `read-error`, `write-error`, `slow-cleanup-read`, and
`start-denied` require an error result containing `No input was sent`, no
keyboard notifications for the request, an unchanged field, and the expected
clipboard writes: none for `read-error` and `start-denied`, and the prepared
text followed by the restored original for `write-error` and
`slow-cleanup-read`. Exit `1` with `unsupported_literal_fallback_attempted`
means the server launched a raw typing helper after the KDE route failed.
`slow-cleanup-read` also requires that cleanup waited for the slow read and
that the original text is back on the clipboard; exit `1` with
`cleanup_restore_write_starved_by_read` means the result reported that the
previous clipboard text could not be restored.

For `empty-text`, exit `0` requires a successful result containing
`No input was sent`, with no clipboard read or write, no portal session, no
keyboard notifications, and an unchanged field before the follow-up Escape.
Exit `1` with `empty_text_reached_input_route` names the events that the
request caused.

For `late-sent`, exit `0` requires the whole chord, a V that is down for less than
KDE's default repeat delay, the synthetic paste, and an error that says that a key
was answered late. Exit `1` with `started_paste_cut` lists the keys and the result
of a paste that was cut after its first key. Exit `1` with
`late_paste_reported_as_plain_success` prints a result without that error.

For the control, `cancel-dispatched`, `paste-reply-timeout`, `late-sent`, and
the exit cases that restore the clipboard, exit `0` also requires exactly one
restoration, at least 1.5 seconds after the last key release. Exit `1` with
`clipboard_restored_before_paste_settled` lists the times. `late-refused` is a
refusal case: it requires no keys and an immediate restoration.

The exit cases require one released chord, the synthetic paste, the expected
exit status, and no clipboard text on stderr. `exit-second-signal` also requires
Control's release within 2.5 seconds of the V press. It and `exit-restore-fails`
require the prepared text to stay on the clipboard and one stderr line that says
so. The latter also requires a single restore attempt. The
`-closed-stderr` variants require the same, apart from the line itself.

For `key-reply-withheld`, exit `0` requires the key's two releases, exit status 0,
and a response that says once that input may be partial. Exit `1` with
`stopped_key_omitted_partial_input` prints the message.

For `start-hangs`, exit `0` requires the queued Escape to succeed while `Start`
is still unanswered; exit `1` with
`unanswered_portal_start_kept_the_input_queue` means that it did not.

In every case, exit `1` with `paste_chord_not_layout_independent` means the
uncancelled control sent a chord that does not paste under the remapped
layout, such as the physical Ctrl and QWERTY V keycodes.

Other nonzero exits supply no passing evidence. Keep the original
prepared-write RED directory and its recorded fixture digest when running
a successor.

The fake services do not expose an observable wait at the inner portal
input lock or control the private bus daemon's portal-owner lookup reply.
No KDE portal backend runs here, so the server does not ask one whether it
handled the keys; `scripts/paste_backend_test.py` covers that.
The portal Start controls cover session setup. The prepared-write and
first-key controls cover the corresponding transport replies. The inner
waits and native KDE behavior require separate evidence.

The `cancelled_wtype_retry_never_starts_input` and
`cancelled_xdotool_retry_never_starts_input_or_fallback` Rust tests use
write-held marker-only executables to exercise busy retries in the wtype and
xdotool helper paths. Each pairs a cancelled retry with an uncancelled retry
and checks the launch marker. The
`plasma_without_desktop_variable_can_reach_raw_fallbacks` test checks the
backend-selection predicates without changing the process environment; a KDE
paste failure is terminal, so those predicates no longer route a failed KDE
paste to another backend. These controls exercise the helper and policy
seams; they do not observe a native compositor or a full portal-to-helper
transition.
