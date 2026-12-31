---
name: computer-use-linux
description: "Linux desktop observation and control via native Pi tools or the computer-use-linux MCP server: accessibility trees, screenshots, window targeting, and input synthesis (click, type, scroll)."
author: agent-sh
license: MIT
platforms: [linux]
compatibility: "Native Pi tools require Pi 0.84.4+ and Node.js 22.19+; the standalone CLI/MCP server supports Node.js 18+."
---

# computer-use-linux

Use `computer-use-linux` when an agent needs to observe or operate a local Linux desktop: inspect the accessibility tree, list/focus windows, take screenshots, click, scroll, type, press keys, or invoke AT-SPI actions.

## When to Use

Use this skill when:

- The user wants the agent to control a Linux GUI app.
- You need desktop state from AT-SPI, screenshots, or compositor window metadata.
- You are configuring the `computer-use-linux` MCP server for your agent.
- A desktop action needs target-aware input instead of blind shell commands.

Do not use this for remote browsers, websites, or headless automation when a browser-specific tool is available. Do not assume desktop actions are safe just because the MCP connection works.

## Install

Pick the install that matches how you will run this skill. You can use both.

### Claude Code or Codex plugin

```bash
claude plugin marketplace add agent-sh/computer-use-linux
claude plugin install computer-use-linux@computer-use-linux
# or, in Codex:
codex plugin marketplace add agent-sh/computer-use-linux
codex plugin add computer-use-linux@computer-use-linux
```

The plugin registers the MCP server and downloads the pinned, sha256-verified
release binaries on first start. It does not put `computer-use-linux` on
`PATH`; shell commands in this skill need the CLI install below. Set
`COMPUTER_USE_LINUX_BIN` to run a local build instead.

### Pi native tools

```bash
pi install npm:@agent-sh/computer-use-linux
```

This enables Pi's `computer_use_linux_*` tools. It does not put
`computer-use-linux` on `PATH`. Shell commands in this skill (`doctor`,
`setup`, `setup-window-targeting`, `guard-accessibility`, the MCP `command`
config, and Verification) need the CLI install below.

### Shell CLI / MCP server

Use this when you need `computer-use-linux` on `PATH` for the commands in this
skill.

```bash
npm install -g @agent-sh/computer-use-linux
computer-use-linux doctor | jq .readiness
```

Rust users can install from crates.io:

```bash
cargo install computer-use-linux
computer-use-linux doctor | jq .readiness
```

If `doctor` reports missing input or accessibility support, run:

```bash
computer-use-linux setup
computer-use-linux setup-window-targeting
computer-use-linux doctor | jq .readiness
```

If `doctor` selects ydotool as the input backend, also enable its per-user daemon with `systemctl --user enable --now ydotoold`. Direct uinput, X11 xdotool, and RemoteDesktop portal input do not require `ydotoold`.

On niri, export the session's `NIRI_SOCKET` to the server. Window listing and
exact focus use `niri msg` with a direct IPC fallback. Missing positions or
unknown/mixed output scaling leave window-relative coordinates unavailable;
focus the target and inspect a fresh full-screen screenshot before using
desktop coordinates.

On GNOME Wayland, log out and back in after `setup-window-targeting` if the GNOME Shell extension was newly installed.

For MCP hosts with `COMPUTER_USE_LINUX_NOTIFY_ON_COMPLETE=1`, call the optional
`complete_interaction` tool once after finishing desktop interaction. A skipped
cue is not a task failure. This notification does not guarantee exclusive
desktop ownership or that other clients have stopped sending input.
This applies only to directly spawned MCP hosts, not the native Pi extension.

`setup_accessibility` verifies the saved GNOME `toolkit-accessibility` key
separately from runtime AT-SPI. Inspect its warning and readback before assuming
new apps can expose trees. Other accessibility tools may change the key later;
setup does not hold it enabled continuously.

### Optional foreground accessibility guard

Skip unless: the user explicitly wants GNOME's saved `toolkit-accessibility`
setting kept enabled while desktop automation runs.

Run `computer-use-linux guard-accessibility` in a foreground terminal. It
registers a passive AT-SPI window-activation listener and watches/reasserts the
saved key with readback. The setting affects all apps for the current user.
`mcp`, setup, and `get_app_state` never start this guard automatically.
Stop with Ctrl-C or SIGTERM before intentionally disabling accessibility.
Stopping ends writes and removes its listener without disabling other clients
or restoring a previous saved value. Apps launched during a reset/reassertion
race may still need restarting; do not claim a complete GNOME toggle fix.

## Configure Your Agent

The `computer-use-linux` binary is an MCP server. Configure it as a stdio MCP server in your agent of choice:

```json
{
  "command": "computer-use-linux",
  "args": ["mcp"]
}
```

If the binary is not on `PATH`, use the absolute path (typically `~/.local/bin/computer-use-linux` or the npm global bin directory).
Pi native tools skip this MCP `command` config; see [Pi setup](references/pi-setup.md).

### Host-specific guides

- [Hermes setup](references/hermes-setup.md)
- [Pi coding agent setup](references/pi-setup.md)

## Procedure

1. In Pi, call `computer_use_linux_tools` with the exact tools or capability you need. Enabled tools use the `computer_use_linux_<name>` prefix, appear starting on the next model turn, and remain active for the session.
2. Begin every desktop-control turn with `get_app_state`, scoped to the app you are working in: pass `app_name_or_bundle_identifier` or a window target (`window_id`, `pid`, `app_id`, `wm_class`, `title`). Without a target the result is the whole desktop AT-SPI tree, `tree_scoped` is `false`, and `message` warns; that can flood context. Use `include_screenshot: false` when the accessibility tree is sufficient. If `accessibility_tree_truncated` is `true`, the tree is incomplete: scope to a narrower target and raise `max_nodes` or `max_depth` (hard caps 2000 and 64) rather than lowering them. The compact readiness block identifies missing setup.
3. Use `doctor` only when you need the full diagnostic report.
4. If `can_build_accessibility_tree` is false, run `setup_accessibility` and restart the target app.
5. If `can_query_windows` is false on GNOME Wayland, run `setup_window_targeting` and ask the user to log out and back in if setup says the shell extension needs a reload.
6. Before targeted input, call `list_windows` or `focused_window` and verify the intended window by title, app id, pid, or wm class.
7. Prefer semantic targeting from `get_app_state`: use element indices or role/name/text/states selectors, and pass the `snapshot_id` of the result they came from. Each committed `get_app_state` replaces the one cached tree; a `click`, `scroll`, `perform_action`, or `set_value` call that passes a replaced snapshot's `snapshot_id` with an index (or, on `click`, `perform_action` and `set_value`, a selector) is refused before any input, so take the indices and `snapshot_id` from the newest result. A `perform_action` or `set_value` call that passes an `element_identifier` is not checked against `snapshot_id`, because the identifier names the AT-SPI object itself.
8. Use coordinates only when the UI surface has no useful accessibility tree.
9. For text input, prefer `type_text` with a target selector (`window_id`, `pid`, `app_id`, `wm_class`, `title`, `tty`, `terminal_pid`, `terminal_command`, or `terminal_cwd`) rather than relying on current focus.
10. After mutating actions, re-check state with `get_app_state`, `focused_window`, or an app-specific readback. A successful `type_text` result describes dispatch, not insertion; follow [Verify desktop input](references/input-verification.md) before claiming text landed.

`type_text` accepts at most 1000 Unicode characters and 4000 UTF-8 bytes per request. Larger input is rejected before focus or input changes. A timeout or cancellation can leave a typed prefix; inspect the target before retrying. Send larger text as separate bounded requests. `set_value` accepts at most 65536 UTF-8 bytes.

Each `type_text`, `press_key`, `click`, `scroll`, `drag`, `perform_action`, and `set_value` call has 60 seconds to send its input, counted from its start: waiting for earlier input or for a consent dialog uses that time. A KDE clipboard paste is refused if less than 4.5 to 7 seconds are left, depending on the text's length; once its first key is sent, the 60 seconds no longer stop it, so the call can take longer, but it fails if the portal takes more than 3 seconds to answer a key. If the portal answers a typed character or the main key of a shortcut, but takes more than 200 milliseconds, the `type_text` or `press_key` call still sends its keys but ends with an error, because keys may have repeated. If no answer comes within 3 seconds, `type_text` stops there, so the text may be partial. A late answer about a modifier, such as Ctrl, is no error; after a late answer to its press, the call checks the target window's focus again before the main key. On KDE, if the portal's KDE backend serves the session and offers the remote desktop interface, such a call is refused before its first key if that backend does not answer within half a second, and it ends with an error if the backend does not confirm the last release. That error comes with a held-key warning unless the backend has left the bus, because KDE then releases the keys. A portal session that this backend serves ends when the backend stops or restarts, and the next call starts a new one. The server asks the KDE backend once, when the session opens, and assumes that it serves the session unless it answers that it does not. If the desktop itself stalls between a key's press and its release, the key can repeat although the call reports success, so check the result where it matters. `type_text` then has at most 13 seconds for key-release and clipboard cleanup. After a KDE clipboard paste, cleanup waits 1.5 to 4 seconds from the release of the paste keys, depending on the text's length, and then tries once to put the previous text back, also if the call failed, was cancelled, or ran out of time. It restores only if the clipboard still holds the pasted text when it checks; a copy made between that check and the write can be lost. Only text is restored. If the clipboard held no text before, the pasted text can stay on it without a warning. If the clipboard cannot be read or written in time, the pasted text can stay on it; the result then carries a warning, and a line on stderr says so. Cancelling a call, closing the server's stdin, or ending the server with SIGTERM or SIGINT stops input that has not been sent, with one exception: a key chord that has started through the desktop portal, including a KDE paste, has up to one second in total to send its remaining keys. The server then tries to release held keys and buttons. If the release cannot be confirmed, a key or button can stay down. The call's result says so if the client still receives it, and for the portal a line on stderr does too. A named window is checked again right before the input, and the call is refused if it lost focus. A KDE clipboard paste is also refused if Klipper no longer holds the text to paste; a copy made after that check, or one that Klipper may not report (such as a password manager's), can be pasted instead. Both checks run again once the shortcut's modifiers, such as Ctrl, are down, and if Klipper then takes more than 200 milliseconds to answer, the paste is refused and the clipboard is restored as described above. A window change in the last moments before the main key, such as V, typically about 30 milliseconds but longer if Klipper answers slowly, can still send the paste to the other window. For an accessibility change (`perform_action`, `set_value`, or a plain click on an element that has an action), the element's owning application is checked instead, not the window's focus. Such a call waits for the application's answer until it is cancelled or its 60 seconds end. It then fails, and the change may have been applied or may still be applied later, so inspect the application before retrying. If the accessibility connection is lost first, the call fails the same way. Before the server sends another accessibility change to an application that has not answered one, it checks that the application still answers. If it answers within a second, the change is sent, and the reply says that an earlier edit is still unconfirmed and may have opened a dialog, unless the application has answered that edit by then. If no answer comes within a second, the change is refused, because the earlier one could still overwrite it. The refusal gives that reason and says that no input was sent. This relies on the application handling its messages in order. If the application has left the accessibility bus, the earlier edit no longer counts, and the call fails as it does for any application that is not there. Other applications are not affected. Keyboard and pointer input is not refused, because it may be needed to recover the application. If such a call names a window or an element that the server already knows belongs to that application, its reply warns that an earlier edit is unanswered and may still be applied. Once no answer can come any more, because the accessibility bus has stopped waiting or the connection was lost, only a call that names an element still gets this warning.

Before the server exits, it stops the input calls in progress in the same way, tries to release their keys and buttons, lets a sent paste settle, and tries once to restore the clipboard, on the same condition. That takes up to 15 seconds, and up to 5 more after stdin closes. A second signal ends it at once, which can leave a key or button held down or the pasted text on the clipboard. For the clipboard, a line on stderr says that the previous contents were not restored. Many clients close stdin, send SIGTERM a few seconds later, and SIGKILL soon after, so the full time helps only where the client allows it.

Plain left element/index/selector `click` prefers native AT-SPI `click`,
`press`, or `toggle` over toolkit bounds, avoiding coordinate
conversion when available. This preference does not replace a coordinate click
with an arbitrary action name. Explicit `x`/`y`, right clicks, and double/multiple
clicks retain pointer semantics.
Use `perform_action` explicitly for entry `activate` or slider `jump`; `click`
never substitutes those actions, including when bounds are unavailable.

### Screenshot-relative coordinates

Skip unless: a coordinate `click` or `scroll` uses `relative: true`.

Select a target window and use its clipped screenshot crop origin. Divide
preview `x`/`y` by screenshot `scale` first. Widget-local and raw GDK surface
coordinates are not interchangeable with that origin; missing window targets
are rejected. For calibration, use the repository's
`examples/coordinate_probe.py`: select the green square from the screenshot
and require a delivered-event `hit: true`. Do not pass widget-local `(85, 85)`
directly to a window-relative click.

## Pitfalls

- Already-running GTK, Qt, and Electron apps may need a restart after AT-SPI is enabled.
- GNOME may show a portal prompt on the first screenshot or `get_app_state` call with screenshots enabled.
- On GNOME Wayland, the remote-control portal asks on each new `computer-use-linux` process. `COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP=1` in the server environment asks the portal to remember the grant (GNOME starts with the remember box checked). Later processes reuse a single-use restore token stored mode 0600 in the user state directory. Unset is the default and prompts every time. The flag does nothing when ydotool, not the portal, is the input backend.
- Desktop input is stateful. Avoid concurrent tool calls against this MCP server.
- `type_text` refuses, without sending input, when no layout-safe literal backend is available. It does not fall back to raw ydotool typing unless `COMPUTER_USE_LINUX_FORCE_YDOTOOL_KEYBOARD=1` opts into that layout-dependent behavior.
- An explicit `get_app_state` scope that does not resolve returns an error. Element actions refuse until a later `get_app_state` returns and replaces that result; they also refuse whenever the element's current owner cannot be verified. Obtain a fresh scoped `get_app_state` that resolves before acting.
- Pi serializes the native Computer Use tools and keeps one process for the session. If that process exits, do not replay an ambiguous mutating call; obtain a fresh `get_app_state` before another element-based action.
- `click`, `drag`, `press_key`, `type_text`, `perform_action`, and `set_value` can change real application state.
- When ydotool is selected, `ydotoold` should run as a per-user service with its socket under `/run/user/$UID`, not as a system-wide service.
- The optional ydotool backend requires version 1.0.3 or newer; `doctor` rejects older or semantically incompatible CLIs even when `ydotoold` is running.
- On COSMIC, the standard npm, Cargo, and install-script paths install the `computer-use-linux-cosmic` helper automatically. Manual binary installs must copy both binaries.

## Verification

Pi-only installs: enable and call `computer_use_linux_doctor` as in
[Pi setup](references/pi-setup.md). Shell `computer-use-linux doctor` needs
the CLI on `PATH`.

Run:

```bash
computer-use-linux doctor | jq .readiness
```

Ready output should have:

- `can_register_mcp_tools: true`
- `can_build_accessibility_tree: true`
- `can_query_windows: true`
- `can_send_development_input: true`
- `can_capture_screenshots: true`
- `blockers: []`

Then test with your agent by calling the `doctor` tool or asking the agent to list desktop windows.
