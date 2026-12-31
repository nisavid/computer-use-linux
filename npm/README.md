# computer-use-linux

NPM wrapper for the `computer-use-linux` MCP server, published as
[`@agent-sh/computer-use-linux`](https://www.npmjs.com/package/@agent-sh/computer-use-linux).

Security note: this server can control the local Linux desktop. Tools such as
`click`, `type_text`, `press_key`, `perform_action`, and `set_value` are
mutating and can change real application state. The MCP tool list includes
`ToolAnnotations` so hosts can distinguish read-only observation from mutating
desktop actions.

`type_text` accepts at most 1000 Unicode characters and 4000 UTF-8 bytes per request. Larger input is rejected before focus or input changes. A timeout or cancellation can leave a typed prefix; inspect the target before retrying. Send larger text as separate bounded requests. `set_value` accepts at most 65536 UTF-8 bytes.

Each `type_text`, `press_key`, `click`, `scroll`, `drag`, `perform_action`, and `set_value` call has 60 seconds to send its input, counted from its start: waiting for earlier input or for a consent dialog uses that time. A KDE clipboard paste is refused if less than 4.5 to 7 seconds are left, depending on the text's length; once its first key is sent, the 60 seconds no longer stop it, so the call can take longer, but it fails if the portal takes more than 3 seconds to answer a key. If the portal answers a typed character or the main key of a shortcut, but takes more than 200 milliseconds, the `type_text` or `press_key` call still sends its keys but ends with an error, because keys may have repeated. If no answer comes within 3 seconds, `type_text` stops there, so the text may be partial. A late answer about a modifier, such as Ctrl, is no error; after a late answer to its press, the call checks the target window's focus again before the main key. On KDE, if the portal's KDE backend serves the session and offers the remote desktop interface, such a call is refused before its first key if that backend does not answer within half a second, and it ends with an error if the backend does not confirm the last release. That error comes with a held-key warning unless the backend has left the bus, because KDE then releases the keys. A portal session that this backend serves ends when the backend stops or restarts, and the next call starts a new one. The server asks the KDE backend once, when the session opens, and assumes that it serves the session unless it answers that it does not. If the desktop itself stalls between a key's press and its release, the key can repeat although the call reports success, so check the result where it matters. `type_text` then has at most 13 seconds for key-release and clipboard cleanup. After a KDE clipboard paste, cleanup waits 1.5 to 4 seconds from the release of the paste keys, depending on the text's length, and then tries once to put the previous text back, also if the call failed, was cancelled, or ran out of time. It restores only if the clipboard still holds the pasted text when it checks; a copy made between that check and the write can be lost. Only text is restored. If the clipboard held no text before, the pasted text can stay on it without a warning. If the clipboard cannot be read or written in time, the pasted text can stay on it; the result then carries a warning, and a line on stderr says so. Cancelling a call, closing the server's stdin, or ending the server with SIGTERM or SIGINT stops input that has not been sent, with one exception: a key chord that has started through the desktop portal, including a KDE paste, has up to one second in total to send its remaining keys. The server then tries to release held keys and buttons. If the release cannot be confirmed, a key or button can stay down. The call's result says so if the client still receives it, and for the portal a line on stderr does too. A named window is checked again right before the input, and the call is refused if it lost focus. A KDE clipboard paste is also refused if Klipper no longer holds the text to paste; a copy made after that check, or one that Klipper may not report (such as a password manager's), can be pasted instead. Both checks run again once the shortcut's modifiers, such as Ctrl, are down, and if Klipper then takes more than 200 milliseconds to answer, the paste is refused and the clipboard is restored as described above. A window change in the last moments before the main key, such as V, typically about 30 milliseconds but longer if Klipper answers slowly, can still send the paste to the other window. For an accessibility change (`perform_action`, `set_value`, or a plain click on an element that has an action), the element's owning application is checked instead, not the window's focus. Such a call waits for the application's answer until it is cancelled or its 60 seconds end. It then fails, and the change may have been applied or may still be applied later, so inspect the application before retrying. If the accessibility connection is lost first, the call fails the same way. Before the server sends another accessibility change to an application that has not answered one, it checks that the application still answers. If it answers within a second, the change is sent, and the reply says that an earlier edit is still unconfirmed and may have opened a dialog, unless the application has answered that edit by then. If no answer comes within a second, the change is refused, because the earlier one could still overwrite it. The refusal gives that reason and says that no input was sent. This relies on the application handling its messages in order. If the application has left the accessibility bus, the earlier edit no longer counts, and the call fails as it does for any application that is not there. Other applications are not affected. Keyboard and pointer input is not refused, because it may be needed to recover the application. If such a call names a window or an element that the server already knows belongs to that application, its reply warns that an earlier edit is unanswered and may still be applied. Once no answer can come any more, because the accessibility bus has stopped waiting or the connection was lost, only a call that names an element still gets this warning.

Before the server exits, it stops the input calls in progress in the same way, tries to release their keys and buttons, lets a sent paste settle, and tries once to restore the clipboard, on the same condition. That takes up to 15 seconds, and up to 5 more after stdin closes. A second signal ends it at once, which can leave a key or button held down or the pasted text on the clipboard. For the clipboard, a line on stderr says that the previous contents were not restored. Many clients close stdin, send SIGTERM a few seconds later, and SIGKILL soon after, so the full time helps only where the client allows it.

Discovery responses expose process names and PIDs without process arguments or terminal working directories. Detailed metadata stays internal for terminal selectors.

Plain left `click` by element index or selector prefers a native AT-SPI
`click`, `press`, or `toggle` action over toolkit bounds,
avoiding pointer-coordinate conversion when that action is available. Explicit
`activate`/`jump` requests belong in `perform_action`, not `click`, even when
bounds are missing. Explicit
`x`/`y`, right clicks, and multi-clicks retain pointer semantics. For coordinate
`click` or `scroll` with `relative: true`, use the clipped target-window
screenshot crop origin and divide preview coordinates by screenshot `scale`.
Do not use widget-local or raw GDK surface coordinates. A window target is
required.

```bash
npm install -g @agent-sh/computer-use-linux
computer-use-linux doctor
pi install npm:@agent-sh/computer-use-linux
hermes skills tap add agent-sh/computer-use-linux
hermes skills install agent-sh/computer-use-linux/computer-use-linux
hermes mcp add computer-use-linux --command computer-use-linux --args mcp
hermes mcp test computer-use-linux
hermes mcp configure computer-use-linux
```

For an optional MCP completion notification, set
`COMPUTER_USE_LINUX_NOTIFY_ON_COMPLETE=1` in the server environment and have the
agent call `complete_interaction` after its desktop work. `notify-send` must be
installed with an available desktop notification service. The cue is best effort
and does not provide exclusive desktop ownership.
This cue is available only to directly spawned MCP hosts; the native Pi extension
does not yet forward the flag or include the tool in its catalog.

On GNOME Wayland the remote-control portal asks again for every new server
process. Set `COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP=1` in that process's
environment to reuse a restore token instead. The first dialog still appears.
Leave it unset to keep the prompt. The repository README records where the
token is stored and who can read it.

On niri, export the session's `NIRI_SOCKET` to the server. Window listing and
exact focus use `niri msg` with a direct IPC fallback. Missing positions or
unknown/mixed output scaling leave window-relative coordinates unavailable;
focus the target and inspect a fresh full-screen screenshot before using
desktop coordinates.

If accessibility is disabled, run `computer-use-linux setup`. Setup writes and
reads back GNOME's `toolkit-accessibility` setting and warns if only runtime
accessibility is available. Restart target apps if their trees remain empty.

To explicitly keep that saved setting enabled during desktop automation, run
`computer-use-linux guard-accessibility` in a foreground terminal. It registers
a passive AT-SPI window-activation listener and reasserts the current user's
GNOME `toolkit-accessibility` key after resets, verifying each write by readback.
This affects other apps using the same user setting. MCP, setup, and
`get_app_state` never start it automatically. Stop with Ctrl-C or SIGTERM before
disabling accessibility; stopping removes its listener and ends writes without
disabling other clients or restoring an old value. An app launched during a
reset may still need restarting, so this is not a complete GNOME toggle fix.

The generated Hermes config should look like this:

```yaml
mcp_servers:
  computer-use-linux:
    command: computer-use-linux
    args: ["mcp"]
    timeout: 120
    connect_timeout: 30
```

The package downloads the matching Linux x86_64 or aarch64 binary from the
GitHub release for this package version and verifies digests bundled in the npm
package before installing it. Downloaded checksum files are not trusted. HTTPS
mirrors must serve the same pinned bytes; HTTP bases and redirects are rejected.
It also installs the matching `computer-use-linux-cosmic` helper
used for COSMIC desktop window targeting.

When installed through Pi, the package supplies native, dynamically loaded
`computer_use_linux_*` tools. No separate MCP adapter or manual MCP
configuration is required. Native tools require Pi 0.84.4 or newer; the
standalone CLI wrapper retains Node.js 18 support.

If you already built or installed the binary yourself, set
`COMPUTER_USE_LINUX_BIN=/path/to/computer-use-linux` to make the wrapper use
that executable instead.

## GNOME window-control consent

The optional extension asks for desktop approval within 20 seconds on the first
window request from each client connection. A long-lived MCP server reuses its
connection; each new CLI process requests approval. Denial is cached for up to 64
live connections; a new denial beyond that bound evicts the oldest. Restart the
client to ask again. Once the denial cache fills, new prompts are limited to
one every five seconds until extension reload; retry after that cooldown.
Denied connections do not consume the separate 64-approved-client limit.
The dialog identifies a
bus-reported process ID, not a trusted application: approve only requests you
initiated. `doctor` checks interface availability without prompting. After an
extension update, log out and back in to replace the loaded code.
