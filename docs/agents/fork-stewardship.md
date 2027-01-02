# Fork stewardship

## Current policy

`nisavid/computer-use-linux` is a maintained fork of
`agent-sh/computer-use-linux`. The synchronized baseline is upstream `main` at
`23127f24431f73340799b60856154891fc9b1127` (release v0.7.10), merged in
`efedb9c107a49100c8d69eeffb9610dee1181d7a`. The onboarding baseline was
`663930fef8d1bee64b7b8f833b68cff3196059e3`.

The fork carries these runtime behavior changes:

- `type_text` bounds each request to 1,000 characters and 4,000 bytes, a
  60-second execution deadline, and at most 13 seconds of key-release and
  clipboard cleanup that keeps input serialization even when the caller drops
  the request.
- KDE clipboard typing sends the paste chord as keysyms
  (`Control_L`/`Shift_L` with `v`/`Insert`) through the #50 single-commit
  permit path, not as physical keycodes. It observes request cancellation
  before its first paste key submission. The commit checks the named window's
  focus and then that Klipper still holds the text, because the user can copy
  something else during that focus check; if it does not, or does not answer
  within half a second, the paste is refused; a newer copy stays. A copy made
  after the check, or one that Klipper may not report (such as a password
  manager's), can be pasted instead. It restores the previous clipboard text
  only while Klipper still holds the pasted text, once, in the bounded cleanup
  that ends every call, and only once the portal input lock is free.
  If V may have been sent, cleanup first waits 1.5 to 4 seconds, by the
  text's length, from the release of the chord's keys, because the application
  reads the clipboard some time after the chord. A failure, the deadline, a
  cancellation, and a server exit do not shorten that wait. If only modifiers
  were sent, nothing reads the clipboard, so there is no wait. A chord does not
  start when too little of the call's 60 seconds is left for that wait and the
  release. Once its first key is sent, the deadline does not cut it, so on a
  slow portal the call can take longer than its 60 seconds and the cleanup.
  Each key press or release has 3 seconds to be answered; one that is not ends
  the paste with an error. A chord that completes
  frees the input lock after its keys' releases are answered. A chord that fails,
  is dropped with keys held, or got a late answer about V frees it when its
  release task ends. The task sends every release that is still owed, each with an equal share
  of one 1-second bound, and then tries for 1 second to close the portal session.
  If an event or the close was not answered, restoration can run while a key is
  still held; the result then carries a warning, and a line on stderr says so.
  An answered close alone is no proof. All portal sessions on KDE share one input
  device, so a close releases held keys only if no other session is open, and
  the server cannot see other applications' sessions. No warning follows a press
  that the portal refused because sharing had already ended, unless it had
  accepted an earlier key that was still held. The wait for
  the lock is bounded: if it times out, cleanup invalidates the portal session and goes on
  without waiting for it to close. Cleanup bounds the Klipper read and the
  restoring write at 3 seconds each, so a slow read cannot spend the write's
  bound; a read that times out restores nothing. A failed restoration adds a
  warning to the result and one line on stderr, without the text. Every KDE paste failure is terminal (no other route
  runs), and an ambiguous clipboard write is never replayed. A failure
  before the chord's dispatch commit reports that no input was sent. One after
  it, but before V, reports that the text was not pasted. Once V may have been
  sent, a failure warns that input may have landed. Empty text reaches no input route (a successful no-op that
  reports that no input was sent), so an ignored empty clipboard write cannot
  paste the previous clipboard. The constructed public-MCP regression is
  `scripts/kde_paste_cancellation_test.py`.
- xdg-desktop-portal handles one client's calls on several threads, so an event
  that is sent before the previous one was answered can overtake it, and a
  release that overtakes its press leaves the key down. A portal chord and typed
  text therefore wait for each reply before the next event, with one exception.
  A held key repeats, so the main key's release is sent at most 200 milliseconds
  after its press, answered or not. If the press was still unanswered, the
  release is sent again once both have been answered. Without a reply to a
  modifier's press, the main key is not pressed. A paste checks the focus and
  then the clipboard again between the modifier's reply and the main key. That
  clipboard check has only 200 milliseconds; without an answer by then, the
  modifier is released, the text is not pasted, and the previous clipboard is
  restored as described above. The focus is not checked after it, so a window
  change in the last moments before the main key, such as V, typically about 30
  milliseconds but longer if Klipper answers slowly, can still send the paste to
  the other window. Any other chord checks the focus again there only if a reply
  to a modifier's press took more than 200 milliseconds. If a reply about the
  main key or a typed character took that long, the call ends with an error,
  because the key may have repeated, and its session is closed. A modifier does
  not repeat, so its late replies do not count; one that never comes does. If
  the desktop itself stalls between a key's press and its release, the key can
  repeat although the call reports success, so check the result where it
  matters.
- xdg-desktop-portal also answers for a key before its backend has handled it.
  On KDE, a portal chord or typed text therefore asks the backend itself for a
  property (`src/remote_desktop/kde_backend.rs`), because the backend handles
  calls in order. It asks once before the last focus check, and refuses the
  input if no answer comes within half a second. It asks again after the last
  release. Without an answer then, the call ends with an error, and with the
  held-key warning unless the backend has left the bus. It asks the process that
  owned the backend's name when the portal had answered `Start`. The portal
  keeps a session whose backend has gone and goes on accepting its input, which
  then reaches nothing. So once that process loses the name or leaves the bus,
  the server presses no new key or button on the session, though it still sends
  the releases that it owes, and the next call starts a new one. That also
  covers clicks and drags. A backend that has left the bus holds no key, because
  KWin releases its keys; a bus that does not answer does not show that it has
  left. A mouse button can stay down, because a window can miss its release. So
  after the portal has answered a button's release, the server asks the bus
  whether the backend is still connected. If it is not, or if the bus cannot
  say, the click or drag ends with an error and the warning that the button may
  still be held, whatever the portal answered. An `UnknownProperty` error from
  the backend counts as an answer; an `UnknownInterface` error to the first
  question turns the check off for that call. This uses an interface that is
  internal to KDE's portal and shows that the backend handled the keys, not that
  KWin did. Clicks and drags do not ask the backend itself, and other desktops
  have no such check, so a frozen backend goes unnoticed there. Another backend
  can serve the session, as `portals.conf` can choose, while KDE's also runs,
  for example for file dialogs. So once `Start` is answered, the server asks
  KDE's backend, for at most half a second, for the object that a backend keeps
  for each session it serves. If KDE's backend itself answers `UnknownObject`,
  or none is on the bus, and none has left the bus since before the session was
  created, another backend serves the session. There is no check then either,
  and a KDE backend that freezes, starts, or leaves later changes nothing,
  except in a very short window. If KDE's backend exits just after answering
  `UnknownObject`, the server can read the exit before the answer takes effect
  and still end that working session. If one had left since before the session
  was created, the session counts as lost, because a backend that restarted does
  not know its old sessions. That the earlier exit is seen in time relies on the
  server's single-threaded runtime and on the monitor being polled before setup
  reads the replacement's answer, an order that Tokio does not guarantee, so
  this must be revisited if the runtime becomes multi-threaded. If the bus could
  not say which process owns the name, the session is not used. Any other
  answer, or none in time, ties the
  session to KDE's backend. If another one serves it after all, KDE's answers
  and its exit show nothing about the keys: a frozen serving backend can go
  unnoticed, KDE's leaving can wrongly count as a release, with no held-key
  warning, or end a working session, and a freeze of KDE's can make the server
  refuse input that would have worked. The next call after a lost session opens
  a new one, which may show the consent dialog. Qt sends the `UnknownObject`
  error, so another Qt version could change it; the session would then be tied
  as before. It was seen on Plasma 6.8.4 with Qt 6.12.1, where the other backend
  was KDE's own program under another bus name; no other program was tried.
- `src/windowing/backends/kwin.rs`: a window query returns as soon as its
  script answers, also before KWin has replied to `start`, and the script is
  unloaded by a background task. Upstream awaits `unloadScript`, for up to a
  second, before returning; a focus check is such a query, so that wait fell
  between the check and the input. The temporary script file is removed at once.
  A query holds one of 16 slots from before it loads its script until the unload
  has ended, so at most 16 queries or pending unloads exist at once. Each unload
  is given up after 1 s, and its script can then stay loaded. The server's exit,
  within its wait for cleanup, and the `windows` command, before it prints, wait
  until each unload has been answered or given up. An unload names its own
  query's plugin, so it unloads no other query's script. The module's unit tests
  and `tests/kwin_unload_exit.rs` cover it with a fake KWin.
- Literal `type_text` never falls back to raw typing on its own: the xdotool
  and wtype fallback routes refuse, with no layout-safe route it refuses
  before input, and raw ydotool literal typing runs only under
  `COMPUTER_USE_LINUX_FORCE_YDOTOOL_KEYBOARD`, as layout-dependent
  compatibility. By default, non-KDE Wayland sessions prefer portal keysyms
  even when ydotool is available. For targeted literal `type_text`, focus is
  verified again after a portal request before dispatch or fallback. Every
  literal route, not only the KDE route, observes request cancellation before
  dispatch and reports it as "Input cancelled before dispatch. No input was
  sent." `scripts/paste_backend_test.py` covers these routes.
- Every input route (text, keys, pointer input, element actions, and
  `set_value`) goes through the gate in `src/input_gate.rs`. A call gets a
  scope with a 60-second deadline before it waits for the input lock. Each
  sink takes a one-shot permit and commits it after its own waits, right
  before its first irreversible write. The commit checks cancellation, the
  deadline, and the named window's focus or, for an AT-SPI change, the
  element's owner, and the permit owns the admitted text. A sink that sends
  several steps can stop between them, and a running xdotool, ydotool, or wtype
  is killed. In private test sessions, a killed xdotool or ydotool left a letter
  and Shift down and repeating, and a killed wtype left nothing held. So the
  server lifts the keys after killing xdotool or ydotool, but not after wtype.
  If that fails, the call's error says that a key or button may still be held
  down. The server kills a typing program at the latest 4 seconds before the
  deadline, so that lifting the keys fits before it, and starts none after that.
  After a cancellation, a portal chord that was started has up to one
  second in total to complete. A `press_key` chord presses no further key after
  the deadline; the deadline does not stop a KDE paste chord.
  Modifiers that the user held and that `xdotool --clearmodifiers` lifted stay
  up if it is killed. Releases and clipboard restoration need no permit and are
  bounded. Another backend takes over only from one that proved it sent
  nothing. An AT-SPI change that was sent is awaited until its call is
  cancelled or reaches its deadline. The message then says that the change may
  still be applied later, and nothing is retried. It says the same if the
  accessibility connection is lost after the change was sent. A call that stops while it
  focuses its target window starts no further focus change. The window tools
  and screen capture do not use the gate, and neither does input that a program
  started by `run_shell` sends. `tests/input_sinks.rs` lists the functions that
  name a known sink.
- `src/unanswered_edits.rs`: the call itself writes its AT-SPI change, on a
  connection of the change's own. If the call ends before the whole message is
  written, the rest is dropped, nothing more is written on that connection, and
  it is closed. The bus delivers only whole messages, so the application never
  gets the change, and the reply says that no input was sent. The write half in
  `src/atspi_transport.rs` tells when the message is whole. Once it is, a task
  goes on listening for the answer after the call has ended. An application can
  leave a change unanswered because it hangs, or because the change opened a
  dialog and the answer comes when that closes. So before the next change
  (`perform_action`, `set_value`, or a plain click that would use the element's
  action) the server sends the element's object one
  `Accessible.GetRole`, before a window is raised. It is not `Peer.Ping`, which
  a D-Bus library can answer without the application. If an answer or an error
  comes within one second, the change is sent, and the reply says that an
  earlier one is still unconfirmed, unless that one has been answered by then.
  If the read gets no answer within that second, the change is refused, because
  the earlier one could overwrite it.
  This rests on an assumption: an application handles its messages in order, so
  it cannot answer the read before it has started the earlier change. The read
  uses another connection than that change, so the bus must also deliver the two
  in the order they were sent. Keyboard and pointer input is never refused, and
  causes no read. Its reply carries one warning if the call named an element
  with that bus name or a window with that process id. The process id is the one
  that the owner check of the unanswered change had already looked up, so
  nothing is looked up for the warning. An error from the application counts as
  its answer to a change. `NoReply` from the bus does not: the bus sends it when
  the application leaves, but at-spi2's configuration for dbus-daemon also sends
  it after five minutes, and a later answer is not delivered. After that, or
  once the server's own connection is lost, no answer can come. The server then
  keeps only the bus name and the bus's GUID, because another process could get
  the same process id. From then on, input that names only a window of that
  application gets no warning, although the change may still be applied; input
  that names an element does. A record ends with the first successful read, or
  when the bus says that the application's unique name is gone. zbus does not
  keep the sender of a standard error, so after an error the server asks the bus
  with `NameHasOwner`: an application that sends `ServiceUnknown` itself keeps
  its record. If the name is gone, the edit goes on and fails as it would
  without a record. If the bus does not say so in time, the record stays. Any
  other error lets that one edit go but keeps the record: GLib's D-Bus thread
  reports a missing object by itself (read from its source, not tested), and
  because the read goes to the object of the edit, that edit gets the same
  error. Of the three changes, only a plain click ends the record of an
  application that has already left: `perform_action` and `set_value` fail at
  the owner check, before the read. Until such a click, a scroll on an element of
  an application that has left can still carry the warning, which is harmless. A
  record from another accessibility bus is dropped before the next edit; until
  then it can still cause a wrong warning for an element with the same bus name.
  Records are kept in memory for each server process.
  `src/unanswered_edits/tests.rs` and the `unanswered-change` case in
  `scripts/accessibility_scope_test.py` cover it. Upstream does not have it.
- Closing stdin, SIGTERM, and SIGINT cancel every input call. The server then
  waits up to 15 seconds for cleanup, which tries to release keys and buttons before it
  restores the clipboard; a server test adds up the steps' bounds. After closed
  stdin, rmcp first takes up to 5 seconds to finish its responses. A first
  signal after closed stdin does not cut cleanup short. A second signal ends
  it at once, which can leave a key or button held down or the pasted text on
  the clipboard. For the clipboard, one stderr line says that the previous
  contents were not restored. Many clients close stdin, send SIGTERM a few
  seconds later, and SIGKILL soon after, so the full wait helps only where the
  client allows it. The exit kills helpers that run through
  `src/command_runner.rs`, including the command that `run_shell` is running,
  but not what such a command put in a process group of its own.
  `tests/server_exit.rs` and `scripts/kde_paste_cancellation_test.py` cover the
  exit.
- Input and window geometry, absolute pointer setup and drag use cached
  dimensions only (no screenshots), from an earlier explicit capture. Without
  them, optional feedback is omitted, the uinput absolute pointer is not
  created, and actions that need coordinate conversion (portal-mapped click,
  scroll and drag, and window-relative or centered points on a window from the
  GNOME Shell extension, GNOME Shell Introspect or KWin window backend) refuse
  without sending input until an explicit capture records the dimensions.
  When it includes a screenshot (the default), `get_app_state` refuses an
  unresolved, hidden or unfocused window target before capture.
  `scripts/input_observation_test.py` covers the capture boundary.
- `src/server.rs` and `src/atspi_tree.rs`: an explicit `get_app_state` scope
  must resolve; unresolved window and pid scopes refuse, with no fallback
  roots. Element actions (click, scroll, `set_value` and `perform_action`)
  refuse when the scope of the most recently committed `get_app_state`
  snapshot failed or does not contain the element, and require a verified
  current AT-SPI owner, with a 2-second lookup bound. A `get_app_state` that
  finishes after one that started later has committed is refused, returns no
  element indices or `snapshot_id`, and says to use the newer request's result
  and `snapshot_id` or to call `get_app_state` again. An element index or
  selector passed without `snapshot_id` resolves against the most recently
  committed snapshot: an index from an earlier result resolves, once a newer
  `get_app_state` commits, to whichever element has that index in the newer
  snapshot, and the owner check passes against the newer scope. Only a
  `click` or `scroll` that names a target whose pid does not own that element
  catches that mismatch. Application discovery for a window or pid scope is
  bounded at 2 seconds; when it misses, a scope with no explicit application
  name selects the pid's own roots.
  A window target with no known process id gets an
  accessibility error instead of a tree from `get_app_state`, and element
  clicks and scrolls on it (an element index, or a click selector, without
  both `x` and `y`) refuse; a scroll with a lone `x` or `y` takes the
  element's point and its owner check. `scripts/accessibility_scope_test.py`
  covers the public behavior.
- `src/server.rs`: a port of upstream's `snapshot_id` handles (`d58a1e1`).
  Each accepted `get_app_state` commit stores a new id, a random per-process
  prefix and a serial, and the result returns it unless the tree read failed;
  a failed read still commits, so earlier ids stop matching. `click`,
  `scroll`, `perform_action` and `set_value` take an optional `snapshot_id`. A
  call that names its element by `element_index` or selector (`scroll`:
  `element_index` only) and passes an id other than the cached snapshot's is
  refused under the input lock, before any window is raised or input is sent.
  An `element_identifier` is not checked. Only a commit replaces the snapshot:
  a newer request that has started but not committed leaves the earlier id
  current. A client's cancellation does not stop a `get_app_state`: rmcp drops
  its response, but the handler still runs and commits, so the earlier id is
  then refused and the caller calls `get_app_state` again. The `snapshot-id`
  case in `scripts/accessibility_scope_test.py` covers it.
  Deliberate differences from upstream, one per line:
  - No `get_tree_page`, `include_tree` observation or `perform_action` recovery exists here, so none returns or takes a `snapshot_id`.
  - The refusal names "a later get_app_state" as the replacing cause, where upstream names "a later get_app_state, include_tree or perform_action recovery".
  - Ids are assigned only by an accepted commit; a `get_app_state` refused as superseded (fork #73 behavior, absent upstream) stores no snapshot and returns no id.
  - Field and tool descriptions name `get_app_state` where upstream names `get_app_state or include_tree`, and the `scroll` field names only `element_index`.
  - The MCP `instructions` sentence names the four tools and refuses "a call whose snapshot_id does not name the cached snapshot" where upstream says "a call naming a replaced snapshot", and the fork adds sentences on calls without `snapshot_id` and on `element_identifier`.
  - `SKILL.md` step 7 names the four tools and refuses a call that passes a replaced snapshot's `snapshot_id` with an index (or, on `click`, `perform_action` and `set_value`, a selector), where upstream says "a call that names a replaced snapshot", and adds a sentence on `element_identifier`.
  - The README paragraph sits under the input notes and, like `SKILL.md` step 7, omits `get_tree_page` and `include_tree`; the npm README, which has no input contracts section here, and `CHANGELOG.md` are not changed.
  - Unit tests drive the tool handlers against an unresolved cached scope, which refuses before any bus lookup, in place of upstream's `PointerChildHarness` and `perform_element_action_with`, which this fork lacks.
- A successful `type_text` result reports dispatch, not insertion. The KDE
  success message reads "Paste shortcut sent through KDE clipboard
  integration." where upstream reads "Action pasted through KDE clipboard
  integration.", and the server's MCP `instructions` say that a successful
  `type_text` result describes dispatch. The `instructions` also describe the
  layout-safe literal routes and their refusal, the strict accessibility
  scope, and the refusal to capture an unresolved or hidden window target.
  Both skill copies carry the fork-added
  `references/input-verification.md`, a step-10 pointer to it in `SKILL.md`,
  and gotchas for refused raw literal typing and unresolved accessibility
  scopes.

- The GNOME Shell window-control extension requires explicit desktop consent per
  unique D-Bus connection before window or monitor access. Grants are revoked on
  disconnect or reload; the Rust client retains its verified connection per
  Tokio runtime. The installer refreshes enabled extension files and requests a
  session reload. `scripts/gnome_extension_dbus_test.js` covers the bus boundary.

- `src/remote_desktop.rs`: session setup, input, responses, and cleanup are
  pinned to a unique portal owner. Ownership loss permanently revokes cached
  capabilities. Private-bus regressions live in `src/remote_desktop/owner_tests.rs`.
- `src/data_control.rs`: reads the Wayland clipboard in every format, and offers
  formats and reports when each is requested, delivered, or replaced. An offer
  can hold formats back until they are released, and give them out no more once
  the answer to a request for one of them, the mark, was late. A read fails if a
  format does not arrive within the limits. The exception is a picture with a
  PNG that is not empty: a desktop can offer dozens of encodings of it, too much
  to read. So `image/png`, GIF, the SVG, EMF, and WMF names in `MORE_THAN_PNG`,
  and everything that is not an image are required. The names in that list also
  count with parameters, as in LibreOffice's
  `image/svg+xml;windows_formatname="image/svg+xml"`, and in any case; a format
  keeps its full name. `application/x-qt-image`, `image/x-xcf`, `image/bmp`, and
  `image/jpeg` follow in this order, until one of them hits a limit: that one and
  the rest are left out. Other names that start with `image/`, and
  `application/ico` and `text/ico`, are not requested. So a vector image is lost
  beside a PNG if its name starts with `image/` and is not in the list. Only a
  format named exactly `image/png` has this effect. So far only
  `src/clipboard_helper.rs` uses the module; the KDE paste route will (#130). A
  read never requests the X11 protocol names that some programs offer, such as
  `SAVE_TARGETS`: GTK 3, which Firefox and GIMP use, never finishes the answer to
  that one, and answers nothing else until the next copy. It also leaves out
  `application/x-kde-onlyReplaceEmpty`, which Klipper adds when it refills an
  empty clipboard, because KWin refuses such contents while the clipboard holds
  anything. An offer that the compositor refuses is normally reported as an error,
  not as set. But the protocol does not say who set the clipboard, so the module
  recognizes its offer only by the names of the formats. It ignores their order,
  repeats, the X11 protocol names, and `application/x-kde-onlyReplaceEmpty`.
  Another copy with the same names can therefore pass for the offer, with two
  effects. A refused offer can be reported as set. And if such a copy is made
  before the compositor applies the offer, the offer can overwrite it and still be
  reported as if no newer copy was lost. So a report that the offer is set does not
  prove that it owns the clipboard, or that it overwrote nothing newer.
  `src/data_control/io.rs` adapts helpers from upstream v0.7.77's
  `src/niri_clipboard.rs`. The tests run against
  `src/data_control/fake_compositor.rs`, which needs the development dependency
  `wayland-server`.
  `examples/fake_compositor.rs` makes the same compositor a program that the
  Python fixtures can start and control; its header describes the protocol. No
  fixture uses it yet.
- `src/clipboard_helper.rs`: the process that keeps the clipboard's old contents
  after a paste, also when the server ends. The server starts it from its own
  program with the argument `keep-clipboard`, which the help does not list, and
  hands it the contents over a pipe. It replaces only the paste that the server
  names, and ends once something else is copied. If the contents are marked as
  secret, it also gives them up after the fourth late answer to a request for the
  mark. They are then gone from the clipboard, and Klipper may put its newest
  entry there. Before each new offer it checks that nothing else was copied. The
  protocol cannot set the clipboard only on a condition, so a copy or a clear
  between that check and the new offer is overwritten. If the helper notices that,
  it ends, so that the old contents do not stay. It can miss a copy with the same
  format names as its offer, as described for `src/data_control.rs`: the old
  contents then stay in the place of the newer copy. After the helper has ended,
  Klipper may put its newest entry on the clipboard, but both the old contents and
  the newer copy can be gone, and nobody is told. Nothing starts the
  process yet (#130). The module is public, but hidden from the documentation, so
  that `tests/clipboard_helper.rs` can use it with the built program.
- `src/x11_display.rs`: pre-capture image budgets, bounded incoming X11 frames
  and independent reply/unsolicited-event byte budgets, and rejection of
  unsolicited descriptors. Source pixel and decoded-byte limits are shared through `src/screenshot.rs`/`src/lib.rs`.
- `src/server.rs` and `src/terminal.rs`: discovery serialization omits process arguments and terminal working directories while internal filtering and selectors retain them. Pi catalog hashes reflect the minimized schemas.

- `src/windowing/target.rs`: standalone app ID, WM class, and title selectors
  require a unique match, and title selectors prefer an exact match before
  falling back to a substring. Regression coverage lives in
  `src/windowing/mod.rs`.
- `src/atspi_tree.rs`: discovery deadlines, provider metadata budgets, and the
  strict root selection described above; the CLI `state <app>` command errors
  when no root matches its application filter.
  `src/atspi_transport.rs` caps incoming D-Bus frames before allocation, and
  its write half tells whether a method call was written whole (see
  `src/unanswered_edits.rs` above); the transport is wired through `src/lib.rs`.

Upstream package and binary identities remain unchanged. The fork's carried
agent-maintenance and drift-monitoring infrastructure includes:

- fork additions to upstream's `.agnix.toml`
- `.agents/fork-ops.toml` and `.agents/bootstrap-fork-ops.sh`
- `AGENTS.md`
- `docs/agents/`
- `.agents/upstream-drift.sh` and `.github/workflows/upstream-drift.yml`
- a weekly `schedule` trigger, immutable action pins, and disabled checkout
  credential persistence in upstream's `.github/workflows/ci.yml`

The fork also carries development dependency integrity enforcement:

- `pi/package-lock.json` supplies six missing `@earendil-works/pi-*` child
  tarball digests and omits `@earendil-works/pi-coding-agent`'s
  `hasShrinkwrap` reload flag. The locked graph no longer matches
  `@earendil-works/pi-coding-agent` 0.84.4's published `npm-shrinkwrap.json`:
  the security dependency bumps below update four nested packages
  (`cross-spawn`, `protobufjs`, `undici`, `ws`), replace the nested
  `brace-expansion`, `balanced-match`, `minimatch`, and `semver` entries with
  top-level ones, and remove the nested `@aws-sdk/xml-builder` 3.972.24
  subtree.
- `scripts/check_npm_lockfile_integrity.mjs` and its npm regression test run
  before the Pi CI job installs dependencies. The script checks remote tarball
  URLs, SHA-512 digests, shrinkwrap reload flags, and that every locked copy of
  a package in `pi/package.json`'s `overrides` has the exact version named
  there.
- `CONTRIBUTING.md` records the Pi installation checks and lock regeneration
  constraint.

The fork also carries npm security dependency bumps ahead of the synchronized
v0.7.10 baseline, taking upstream `main` (`5979d6c`) versions where applicable
and rebuilding `pi/extension/mcp-client.bundle.cjs` and
`pi/extension/THIRD_PARTY_NOTICES.txt` to match:

- PR #121 (every bumped version matches upstream `5979d6c`):
  - `pi/`: `cross-spawn` 7.1.2 (top-level and nested under
    `@earendil-works/pi-coding-agent` 0.84.4 via `overrides.cross-spawn`),
    `vite` 8.4.4, `source-map-js` 1.3.0, and `vite`'s updated transitive graph
    (`rolldown` and `@rolldown/binding-*` 1.5.1, `@oxc-project/types` 0.163.0,
    `postcss` 8.5.35, `nanoid` 3.3.20, `napi-windows-process-start-time`
    0.1.0).
  - `scripts/zod-check/`: `cross-spawn` 7.1.2 and `proxy-addr` 2.0.8.
- PR #122 (every bumped version matches upstream `5979d6c`;
  `scripts/zod-check/` matches upstream `5979d6c` with no version differences):
  - `pi/`: `vitest` 5.0.5 (with `@vitest/mocker` and `@vitest/spy` 5.0.5,
    `chai` 6.3.0, `magic-string` 1.4.3, `obug` 3.0.0, `std-env` 4.3.0,
    `tinybench` 6.2.2, `tinyexec` 1.3.1, `why-is-node-running` 3.2.1;
    `siginfo` and `stackback` removed), `zod` 4.6.7, and nested under
    `@earendil-works/pi-coding-agent` 0.84.4 (top-level in upstream):
    `brace-expansion` 5.0.12, `protobufjs` 7.6.6, and `undici` 8.12.2 (via
    `overrides.undici`; the `brace-expansion` entry is superseded below). PR
    #122 also bumped `@modelcontextprotocol/client`
    and `@modelcontextprotocol/core` to upstream's 2.3.1 (superseded below).
  - `scripts/zod-check/`: `@modelcontextprotocol/sdk` 1.32.0 (`^1.32.0`),
    `@hono/node-server` 2.1.8, `body-parser` 2.4.0 (with nested
    `content-type` 2.1.0 and `iconv-lite` 0.7.3), `fast-uri` 3.1.9, `hono`
    4.13.28, `ip-address` 10.7.4, `qs` 6.16.1, and `zod` 4.6.7.
  - Departures from upstream `5979d6c` in `pi/`: `@earendil-works/pi-ai` and
    `@earendil-works/pi-coding-agent` stay at 0.84.4 (upstream: 1.10.0),
    `typescript` stays at 5.9.3 (upstream: 7.0.2), and the nested
    `@aws-sdk/xml-builder` 3.972.24 entry (with its `fast-xml-parser` 5.7.3
    subtree) is removed so nested `@aws-sdk/core` 3.974.11 resolves to the
    existing top-level `@aws-sdk/xml-builder` 3.972.40 (upstream has top-level
    3.972.41 with no nested entry).
- Ahead of upstream `5979d6c`: `pi/` pins `@modelcontextprotocol/client` 2.6.0
  (with `@modelcontextprotocol/core` 2.6.0 and new dependency
  `@opentelemetry/api` 1.9.1, off by default), ahead of upstream's 2.3.1, to
  update the vendored `fast-uri` inside bundled Ajv (8.18.0) from 3.1.0 to
  3.1.9. The shipped bundle and notices carry `cross-spawn` 7.1.2, `zod`
  4.6.7, `@modelcontextprotocol/client` 2.6.0, `@modelcontextprotocol/core`
  2.6.0, and `@opentelemetry/api` 1.9.1.
- PR #143, development dependencies in `pi/` only: `ws` 8.23.4 (top-level and
  nested, via `overrides.ws`; upstream: 8.23.2), `minimatch` 11.0.31 (via
  `overrides.minimatch`; upstream: 11.0.10) with `brace-expansion` 5.1.6
  (upstream: 5.0.12) and `@isaacs/nonrecursive-glob-match` 1.1.14 (upstream:
  1.1.0), and `semver` 7.8.6 (via `overrides.semver`, matching upstream). The
  shipped bundle and notices are unchanged.

The fork also pins automatic npm/plugin release downloads independently of
downloaded checksums. Version-bound manifests ship with each installer; the
plugin checks cached binaries before reuse and requires curl for HTTPS-only
downloads. The npm publication workflow generates its manifest from immutable
build artifacts. `CONTRIBUTING.md` records the trusted-build update procedure
for source-distributed plugin pins.

The fork release builder in `.agents/fork-release/` constructs the KDE Wayland
x86_64 release unit; `scripts/fork_release_test.py` tests it, and
`.github/workflows/fork-release.yml` runs those tests. The construction helper
and receipt producer beside it, `construct.py` and `construct-in-actions.sh`,
run through the manually dispatched `.github/workflows/fork-release-construct.yml`
(with no write `GITHUB_TOKEN` scope) to build the unit twice, compare and
validate the two outputs on a clean VM, and upload `fork-release-unit`
(`release-unit.tar` and `construction-receipt.json`); see
`docs/agents/release-unit.md` (Construction workflow and receipt) for its trust
boundary, input-record ref, and current limitations. The publisher beside it,
`publish.py`, stages, publishes, and promotes a reviewed unit through the
manually dispatched `.github/workflows/fork-release-publish.yml`;
`scripts/fork_release_publish_test.py` tests the publisher, construction
receipt producer, and both workflows and wrappers against stub endpoints and
local Git remotes, and `fork-release.yml` runs it too. The constructed packages
replace upstream's plugin launcher and pin file with a launcher for one fixed
fork release asset that needs no ARM or COSMIC helper artifact. The repository's
`plugins/computer-use-linux/` source keeps the upstream launcher and pins.

The fork also uses zbus 6 and private AT-SPI bindings in `src/atspi.rs` and
`src/atspi/`. The published AT-SPI wrappers require zbus 5 and its retired
standalone wire-format crates. The private bindings preserve this application's
protocol surface, destination-pinned calls, uncached properties, role/state
labels, and disabled P2P routing. Their isolated D-Bus tests cover wire formats
and connection behavior; the adapted definitions retain upstream MIT attribution
in `THIRD_PARTY_LICENSES/atspi-MIT.txt`. Portal, GNOME, and KWin callers use the
zbus 6 API while retaining their sender, path, and owner checks.

The shared command-output collector waits for stdout and stderr readiness instead
of sleeping between empty reads, while retaining bounded output and deadline
handling. The capability-probe tests cover continuous output and concurrent
output on both pipes.

The three informational retirement exceptions have been removed from
`.cargo/audit.toml`; the existing build-only quick-xml exceptions remain.

The fork also disables upstream's `.github/workflows/sync-reminder.yml` in
GitHub Actions (since 2026-10-01) rather than editing it. That workflow opens
`codex-sync` issues for an embedded copy in `codex-desktop-linux`, which this
fork does not maintain. Keep the file identical to upstream and leave the
workflow disabled.

Update the baseline and this inventory when an accepted upstream sync or a
fork-local product change alters either statement.

## Authority

Use these sources in descending order:

1. Explicit user direction for the active task.
2. Current upstream source, documentation, releases, and maintainer guidance
   for product behavior.
3. Fork-local `AGENTS.md`, `.agents/fork-ops.toml`, and `docs/agents/` policy.
4. Source structure and tests, with important inferences labelled.
5. Prior agent notes only after checking them against current repository state.

Escalate when these sources conflict or a consequential stakeholder policy is
unknown. Record durable fork-policy decisions here and keep the machine-readable
contract aligned.

## Local bootstrap

After a fresh clone, or before an upstream-track operation when
`upstream-main` is missing, run:

```sh
./.agents/bootstrap-fork-ops.sh
```

The script verifies that `origin` names this fork, creates or verifies the
`upstream` remote, sets its push URL to `DISABLED`, fetches upstream `main`, and
verifies the remote-tracking ref. It is idempotent. Stop on an identity mismatch
instead of rewriting an unexpected remote.

## Change targets

- Make product and workflow changes in the fork by default.
- Create engineering issues and Wayfinder tickets only in
  `nisavid/computer-use-linux`.
- Contribute to upstream pull requests or upstream issues only with explicit
  direction for that operation.
- Preserve upstream crate, npm package, binary, extension, and public URL
  identities unless an explicit rebranding task changes that policy.

## Upstream synchronization

Before a broad sync, fetch `origin` and `upstream`; verify current refs,
worktrees, local changes, unpushed commits, and the divergence inventory. The
`upstream` push URL must remain `DISABLED`.

Preserve upstream commit identity when carrying upstream history into the fork.
Use a normal merge commit for a broad sync; do not rebase or squash upstream
history, force-push it into place, or use a forced repository-sync operation.
This rule governs broad upstream synchronization. Fork-local topic pull
requests may still use the repository's normal rebase-merge preference.

The Fork Ops `upstream-main` track is for current upstream inspection. It is not
an autonomous sync authorization. A broad sync still requires explicit task
direction, an updated divergence assessment, and normal review and publication
gates.

## Drift signal

`.github/workflows/upstream-drift.yml` runs weekly and on manual dispatch. It
bootstraps the upstream remote, runs `.agents/upstream-drift.sh`, and keeps one
tracking issue current; `docs/agents/issue-tracker.md` defines that issue's
contract. The fork is `drifted` when fork `main` lacks the latest stable
upstream release, or when an upstream `main` commit has been missing for more
than 14 days. A drifted fork needs a sync decision under the rules above, not an
autonomous sync.

To check drift from a checkout, refresh both refs and run the report:

```sh
./.agents/bootstrap-fork-ops.sh
git fetch origin main
./.agents/upstream-drift.sh
```

`.github/workflows/ci.yml` also runs weekly on `main`, so a stable-toolchain
change such as a new Clippy lint fails a scheduled run instead of the next
unrelated pull request. GitHub sends scheduled-run failure notifications to the
user who last changed the workflow's cron line.

GitHub disables scheduled workflows in a public repository after 60 days
without repository activity. After a quiet period, check
`gh workflow list --repo nisavid/computer-use-linux --all` and re-enable a
disabled workflow with `gh workflow enable --repo nisavid/computer-use-linux`.

## Releases and publication

The selected fork release profile is KDE Wayland on x86_64, delivered through
an immutable remote catalog and, when declared in `allocation.routes`, an
account-importable ZIP. Every declared package uses one full version and the
same checksum-pinned fork runtime. Follow
`release-preparation.md` for version proposals, construction, draft staging,
qualification, publication, stable-catalog promotion, and recovery; its
`release-unit.md` reference defines the builder/publisher interfaces.

The incorporated upstream baseline is verified separately from a latest-release
observation. Preserve the actual incorporated identity and carried divergence;
newer upstream is comparison input until accepted integration establishes it.
The amended allocation decision linked from the procedure controls active
preparation. Preserve prior preparation results as historical evidence.

Version consistency checks cover `Cargo.toml`, the npm wrapper manifest,
launcher, plugin manifests, and `.claude-plugin/marketplace.json`. Bind the
version-derived tag, runtime, checksum pins, packages, and catalog to one
reviewed manifest. Keep upstream product names and crate/npm publishers
unchanged. Never activate those publishers merely by changing their existing
upstream repository guard.

Each release stage retains its current authority and evidence gates. Draft
qualification precedes unchanged-asset publication; ordinary public-download
and route receipts precede guarded movement of `refs/heads/latest-stable`.
Procedure/source implementation alone authorizes no allocation, tag, release,
account upload, publisher activation, or promotion.

## Generated and runtime boundaries

Generated local artifacts include `target/`, `dist/`, and ignored platform
binaries under `npm/bin/`. Their source owners are the Rust and npm manifests,
release workflows, installer scripts, wrapper code, and GNOME extension source.

Installation can write the user binary directory, GNOME extension directory,
user systemd configuration, and the ydotool socket under the user's runtime
directory. The installer may also request privileged dependency installation or
udev configuration. Keep those privileged steps explicit and user-mediated.

## Validation

Match validation to the affected surface. The hosted baseline includes Rust
formatting, build, Clippy, tests, documentation and package checks; installer
regressions; MCP safety checks; Agnix; npm wrapper and version checks; schema
validation; and dependency auditing. Live desktop behavior additionally needs
the compositor-specific matrix described by the active task or maintainer.
