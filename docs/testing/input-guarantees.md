# Check literal routing, capture, and accessibility scope

Three constructed fixtures drive the built `computer-use-linux mcp`
executable over stdio against private fake D-Bus services. They establish
protocol behavior at the server's public MCP interface, not compositor,
toolkit, or kernel-device behavior. They are adapted from the accepted input
corrections: each fake GNOME Shell window-control service also answers the
fork's `Authorize` consent call.

Set `CANDIDATE_BINARY` to the absolute path of the build to check, and keep a
pristine build of the base revision as the negative control. Each fixture
needs Python 3, PyGObject, `dbus-daemon`, and Bubblewrap;
`scripts/paste_backend_test.py` also needs Python D-Bus (`dbus-python`).

## Literal routing and paste cleanup

`scripts/paste_backend_test.py` runs one scenario per invocation against a
fake portal, Klipper, keyboard layout, raw-typing shim, and window control.
It uses private runtime directories and a private bus but reads the caller's
`HOME`, so run it inside a namespace with a private `/tmp`, `/run`, and
network:

```sh
binary=$(realpath "$CANDIDATE_BINARY")
fixture=$(realpath scripts/paste_backend_test.py)
evidence=$(mktemp -d "${TMPDIR:-/tmp}/cul-paste-backend.XXXXXXXX")
scenario=gnome-no-literal-backend
bwrap --ro-bind / / --dev /dev --proc /proc \
  --unshare-pid --unshare-net --unshare-ipc --die-with-parent --new-session \
  --tmpfs /tmp --tmpfs /run --ro-bind "$binary" /tmp/cul \
  --ro-bind "$fixture" /tmp/fixture.py --bind "$evidence" /tmp/evidence \
  -- /usr/bin/python3 -I /tmp/fixture.py --binary /tmp/cul \
  --scenario "$scenario" --save-evidence "/tmp/evidence/$scenario.json"
```

The scenarios that cover the fork's literal-input guarantees are:

- `gnome-portal-with-raw`: a GNOME session types through portal keysyms even
  when a raw ydotool backend is available.
- `gnome-no-literal-backend`: with no portal or wtype, `type_text` refuses and
  sends no raw input. When the host has wtype installed, the fixture runs
  itself again in a nested Bubblewrap namespace that hides it.
- `gnome-forced-raw`: `COMPUTER_USE_LINUX_FORCE_YDOTOOL_KEYBOARD=1` still sends
  one raw typing command.
- `gnome-cancel-start` and `gnome-cancel-raw-probe`: cancellation during the
  portal `Start` or the raw capability probe sends no input.
- `gnome-start-hangs`: cancelling a call whose portal `Start` is never answered
  sends no text, and the next call still gets the input queue.
- `wtype-after-portal-denial`: after a denied portal request moves focus, the
  target window is focused and verified again before wtype runs.
- `gnome-portal-focus-after-grant`: after a granted portal request moves
  focus, the target window is focused and verified again before the first
  keysym, and the text lands only in the target.
- `gnome-cancel-focus-after-grant`: cancellation while that check is in
  progress sends no keysyms.
- `cancel-refocus-paste`, `gnome-cancel-refocus-type`,
  `gnome-cancel-refocus-key`, and `gnome-cancel-refocus-click`: a call
  cancelled while it lists the windows for that check activates no window, and
  the next call sends its key before the list is answered.
- `gnome-late-chord`: a chord whose modifier the portal acknowledges only after
  the call's deadline presses no further key and releases the modifier. It
  takes about a minute.
- `slow-paste`: the portal answers each key a second late. The text lands once, V
  is released before it can repeat, and the result is an error.
- `frozen-paste`: the portal answers no key. Only Control is pressed, its release
  is sent, and the result warns that a key may still be held down.
- `slow-klipper-paste`: Klipper takes 0.35 seconds to answer each read. The check
  before Control allows that; the one after it does not. V is not pressed, Control
  is released, the result says that the text was not pasted, and the previous
  clipboard is restored.
- `ended-paste`: sharing ended before the paste. The first key is refused, and the
  paste fails without that warning.
- `backend-frozen` and `backend-freezes`: KDE's portal backend does not answer the
  server's question before the first key, or the one after the last release, while
  the portal answers every key. The first paste is refused with no key sent. The
  second one fails with the warning. In `paste`, the backend answers both. In the
  KDE scenarios not named here or in the next two entries, no KDE backend runs, as
  when another one serves the portal.
- `backend-restarts`: that backend restarts between two pastes. The portal still
  accepts keys for the first session and drops them. The second paste uses a new
  session and lands.
- `other-backend`: KDE's portal backend runs, but another one serves the session.
  KDE's says that it does not have the session, answers nothing else, and leaves
  during the first of two pastes. Both pastes land in the same session.
- `gnome-slow-type`: the portal answers the first typed character a second late.
  The error says that all of the text was sent and to inspect before retrying.
- `held-paste`, `gnome-held-chord`, and `gnome-held-drag`: a KDE paste, a key
  chord, and a drag fail with a key or button held, and the portal refuses
  both the release and the session close. The result and stderr each warn once
  that a key or button may still be held down. In `closed-paste`,
  `gnome-closed-chord`, and `gnome-closed-drag` the close works but, as on KDE
  while another portal session is open, releases nothing, so both warn too.
- `release-delayed`: clipboard restoration waits for the paste chord's
  release task to end. Here V's release is answered after 1.7 seconds. Control's
  release is sent before that, and the result warns.
- `targeted-copy-before-paste`: another application copies while the server checks
  the target's focus, after the clipboard write. The paste is refused with no key
  sent, and the newer copy stays on the clipboard.
- `targeted-slow-clipboard-check`: Klipper takes 1.5 seconds to answer the
  clipboard check before the paste, and the user changes windows meanwhile. The
  paste is refused with no key sent, the other window's field stays as it was,
  and the previous clipboard is restored.
- `paste`, `clipboard-changed`, `write-error`, `portal-error`,
  `cancel-prepared`, `cancel-dispatched`, and `targeted-no-screenshot`: KDE
  paste, cleanup, and targeted input without screenshots.

The server may omit the response to a cancelled request, as MCP allows. The
fixture orders its reads with a following `ping` and, for the KDE
cancellation scenarios, observes the clipboard after cleanup has settled.
Exit `0` means every assertion passed; the saved JSON lists any failures.

## Incidental capture

`python3 scripts/input_observation_test.py --binary "$CANDIDATE_BINARY"` runs every
case in its own Bubblewrap namespace and writes evidence under a fresh
directory. Non-screenshot actions must make zero screenshot portal requests
and launch no capture command, including denied or failed attempts. The
`explicit-screenshot` cases keep requested capture working.

## Accessibility scope

`python3 scripts/accessibility_scope_test.py "$CANDIDATE_BINARY" --case CASE` runs one
case in a private PID, network, and IPC namespace; `--case all` stops at the
first failure. It also needs `busctl` or `gdbus` in `/usr/bin` or `/bin` (the
fixture's `PATH`): the server's AT-SPI readiness check uses one of them. The
cases cover unresolved window and pid scopes, a window
without a pid, scoped and failed-scope caches, stale and unverifiable owners,
the owner lookup deadline, partial-coordinate scrolls, snapshot serialization,
refusing to capture for an unresolved target, a window scope whose
application discovery misses, which must still return the pid's own tree, and
an earlier `get_app_state` that finishes after a later-started one has
returned, which must be refused without element indices, and `snapshot_id`:
an index or selector naming a replaced snapshot must be refused by every
element tool before any input or window raise, including an earlier result
that finished first once a later-started `get_app_state` commits, while the
current id, no id, and an `element_identifier` still act. In
`unanswered-change`, an application does not answer an action, a click, or a
`set_value`: cancelling that call must let the queued one run, and nothing may
be repeated. While that application still answers reads, further
changes to it must be applied once, and each reply must say that an earlier edit
is still unconfirmed. Once it answers nothing, every further change must be refused
after a single read, with no window raised, while changes to the other
application, keys, and scrolls go through. Only the key and the scroll that name
the first application's window or element carry the warning. Changes must be
accepted without either sentence once it has answered, and after it is killed and
started again. In between, a click on its old element must fail without either
sentence. The fork's AT-SPI bus connection can time out before the owner
lookup's own deadline, so `owner-timeout` accepts either bound as long as the
action refuses.

`cargo test` checks the same rules in `src/unanswered_edits/tests.rs`, on a
private bus or on a fake one, along with what the script does not cover:

- a call that is cancelled or reaches its deadline while the socket has taken
  none of its change, or only the start: the application must get nothing, also
  when the socket takes more again;
- a connection that is lost after the change was sent;
- a bus that stops waiting for the answer while the application is still there
  and recovers later;
- an answer that comes while the next change waits for its read: when it comes
  well before the read's answer, that change's reply must not call the earlier
  one unconfirmed;
- an application that answers the read with an error, also with the one that the
  bus sends for an application that is gone;
- a bus that does not say, or not in time, whether the application is gone;
- another accessibility bus with the same bus names.

## KWin focus answer

On KDE, a named window's focus is read by a temporary KWin script, which sends
its answer to the server over D-Bus. Nothing is awaited between that answer and
what follows it: not KWin's reply to `start`, and not the unload of the script,
which runs in the background for every KWin window query. A KDE paste still asks
Klipper about the clipboard between the focus answer and the paste key.

At most 16 queries or pending unloads exist at once, and each unload is given up
after 1 s. A script whose unload is given up can stay loaded in KWin.

`cargo test` checks this against a fake KWin on a private bus, not a real one:

- The unit tests in `src/windowing/backends/kwin.rs`: a query answers at once
  when KWin never replies to `unloadScript` or to `start`, each unload names its
  own query's script, and a query waits while pending unloads hold every slot,
  until one is given up.
- `tests/kwin_unload_exit.rs`: with a fake KWin that takes 0.5 s to unload, the
  server and the `windows` command exit only after it has unloaded the script,
  also when the command's stdout is closed, and no script file is left.
