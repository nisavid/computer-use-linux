# Verify desktop input

Use an application readback to establish that text or an action landed. A
successful tool response establishes backend dispatch; a clipboard write,
portal reply, or kernel acknowledgement does not establish application input.

## Operate a target

Read this reference before claiming that input landed, and preferably before
operating the desktop. Discover arguments through tool schemas or documentation. For a task
about one application, explicitly target that application in every
`get_app_state` call, including calls made while diagnosing tool usage.

1. Resolve the intended window with `list_windows` or `focused_window`, and
   obtain a fresh `get_app_state` for its PID or window selector. Use
   `include_screenshot: false` when the accessibility tree is sufficient.
   Read this scoped state before activating the window or sending input.
   `app_name_or_bundle_identifier` limits the accessibility tree; a window
   selector supplies the screenshot target.
2. Require the requested scope to resolve. An empty tree or scope error is a
   reason to diagnose that target's accessibility support. Refresh the target
   before using its indices. Element identifiers and indices require a current
   owner matching the scope of the most recently committed snapshot: that of
   the most recent `get_app_state` to finish without being refused as
   superseded. Pass the `snapshot_id` of the result an index or selector came
   from: once a newer `get_app_state` commits, `click`, `perform_action`, and
   `set_value` refuse an index or selector that names the replaced snapshot,
   and `scroll`, which takes an index but no selector, refuses such an index,
   all before any input. Without
   `snapshot_id`, an index resolves against the most recently committed
   snapshot, so an index from an older result resolves to whichever element
   has that index in the newer snapshot. An element identifier is not checked
   against `snapshot_id`.
3. Use `type_text` for text and `press_key` for a deliberate key or chord.
   Keep terminal targets explicit: terminal paste bindings can differ from
   ordinary editable widgets in the same window.
   Keep observation within the requested scope. Input and window actions use
   available metadata or dimensions from an earlier explicit capture for
   geometry; optional landing feedback does not request a screenshot. Unknown
   dimensions can omit a warning or stop required coordinate conversion. Prefer
   semantic input when it is available; obtain separate authorization before a
   screenshot that the task has not requested. Remote-control input consent is
   separate from screenshot consent.
4. Read the resulting value through AT-SPI or the application's own interface.
   Compare it with the requested text, including punctuation, Unicode, and
   newlines. A focused editable role alone does not verify insertion.
5. After an error or cancellation that may have submitted input, inspect the
   application before another mutating call. Cancellation before paste dispatch
   stops the new paste. Cleanup restores previous text only if the clipboard
   still contains the prepared value when it checks, preserving an external
   change made before that check; the check and the restoring write are not
   atomic, and cleanup does not restore MIME data or history. Cancelling text,
   a drag, or a repeated click that is in progress stops it between steps and
   tries to release what it pressed, so part of it may have landed. A key chord
   that has started through the desktop portal, including a KDE paste, usually
   still sends its remaining keys. A cancelled
   accessibility change may still be applied later by an application that was
   not answering, unless the reply says that no input was sent. If a reply says
   that an earlier accessibility edit is still unconfirmed, look for a dialog
   that it opened. While an application has not answered one accessibility change
   and answers nothing else either, later ones to it are refused; keyboard and
   pointer input is not. An ambiguous result does not authorize replay.

Readiness reports describe available capabilities. Layout qualification is
request-specific. Literal text uses a semantic KDE clipboard paste, portal
keysyms, X11 `xdotool`, or compatible Wayland `wtype`. When none of these is
available, `type_text` refuses before input instead of falling back to raw
ydotool typing, whose physical keycodes the active layout reinterprets.
Explicitly forced ydotool keyboard input
(`COMPUTER_USE_LINUX_FORCE_YDOTOOL_KEYBOARD=1`) retains that layout-dependent
compatibility behavior; use application readback before depending on its text
results. Do not change the user's keyboard state or force raw compatibility to
turn a refusal into success.

## Reproduce a failure

Run backend regressions through the public MCP interface in disposable
fixtures. The repository's `scripts/accessibility_scope_test.py`,
`scripts/paste_backend_test.py`, `scripts/kde_paste_cancellation_test.py`,
and `scripts/input_observation_test.py` observe separate application
counters, text, clipboard state, held-key cleanup, and capture requests. Their constructed services establish
protocol behavior, not a compositor or kernel-device qualification.
For non-screenshot input, observe the screenshot portal and capture-command
boundaries as well: a denied or failed screenshot request still exceeds that
operation's observation scope. Require zero incidental capture requests with
cold geometry and unavailable monitor queries, and keep an explicit screenshot
control to verify that requested capture still works.

For compositor tests, use a hidden nested session with its own display, bus,
configuration, runtime directory, and fixture applications. Verify that every
service and window belongs to that session. Keep physical input backends
disabled and accept normal consent only inside the owned session. A Plasma
Activity or virtual desktop still shares the user's input seat.

For uinput device tests, use a disposable guest with its own kernel and input
devices. Keep installed-host daemon or service changes under their separate
adoption authority.

Record the candidate revision, binary digest, requested text and target,
observed application value, backend events, cleanup result, and fixture type.
Use a pristine source build as the negative control. Re-run affected checks
when the candidate or its evidence dependencies change, and stop all owned
test processes when qualification is complete.
