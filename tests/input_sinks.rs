//! Fails when a function that is not listed here uses a name in `SINKS`: a known
//! input sink, or a known helper that leads to one.
//!
//! Each listed route's sink takes a `Permit`, so calling one without the gate
//! does not compile. That cannot stop a new raw route, such as another
//! `Command::new("ydotool")` or a direct `notify_pointer_button`. This check
//! finds those whose names are in `SINKS`.
//!
//! It covers text, keys, pointer input, and element actions, in Rust source. It
//! does not cover window changes or screen capture, which do not use the gate.
//! It matches names, not data flow, so it misses:
//!
//! - a sink or helper whose name has no row. The rows are kept by hand, and
//!   nothing checks that they are complete. A new helper that uses a listed name
//!   must be listed as a site, but calls to that helper are missed until its own
//!   name gets a row;
//! - an alias, a program given by absolute path or built at run time, a program
//!   named inside a shell string, and what a `run_shell` command starts;
//! - D-Bus methods that are not named here;
//! - a further use inside a function that is already listed for that name.
//!
//! The `Status` labels are for reviewers. The test does not check them, nor
//! that a sink commits its permit before it writes.

use std::{collections::BTreeSet, fs, path::Path};
use Status::{Cleanup, Gated, NotInput};

enum Status {
    /// Sends input, or leads to a sink, only with a `Permit` or the `Dispatch`
    /// that it became. Such a function may also release what it pressed.
    Gated,
    /// Needs no permit: only undoes what gated input did, within a bound.
    Cleanup,
    /// Names the sink but sends nothing: a probe, a label, or a report.
    NotInput,
}

/// A sink's or helper's name in source, and each `file::function` that may use
/// it. A name without a closing `(` or quote also matches longer names.
type Sink = (&'static str, &'static [(&'static str, Status)]);

const SINKS: &[Sink] = &[
    // KDE clipboard paste
    (
        "\"setClipboardContents\"",
        &[("src/server.rs::kde_set_clipboard_contents", Gated)],
    ),
    (
        "kde_set_clipboard_contents(",
        &[
            ("src/server.rs::run_kde_clipboard_paste_text", Gated),
            ("src/server.rs::restore_kde_clipboard_text", Cleanup),
        ],
    ),
    (
        "restore_kde_clipboard_text",
        &[("src/server.rs::finish_typing_cleanup", Cleanup)],
    ),
    // Portal keyboard
    (
        "\"NotifyKeyboard",
        &[
            ("src/remote_desktop.rs::notify_keyboard_keysym", Gated),
            ("src/remote_desktop.rs::notify_keyboard_keycode", Gated),
            // Constants: the portal methods a report looks for.
            ("src/diagnostics.rs::", NotInput),
        ],
    ),
    (
        "notify_keyboard_",
        &[
            ("src/remote_desktop.rs::send", Gated),
            ("src/remote_desktop.rs::tap", Gated),
            ("src/remote_desktop.rs::notify_keyboard_key", Gated),
            // Releases held keys.
            ("src/remote_desktop.rs::drop", Cleanup),
        ],
    ),
    // A modifier or a pointer button.
    (
        "release_guard.press(",
        &[
            ("src/remote_desktop.rs::click_at", Gated),
            ("src/remote_desktop.rs::drag_between", Gated),
            ("src/remote_desktop.rs::send_key_chord", Gated),
        ],
    ),
    (
        "release_guard.tap(",
        &[
            ("src/remote_desktop.rs::type_keysyms", Gated),
            ("src/remote_desktop.rs::send_key_chord", Gated),
        ],
    ),
    (
        "press_key_chord(",
        &[
            ("src/server.rs::press_key_in_scope", Gated),
            ("src/server.rs::run_kde_clipboard_paste_text", Gated),
        ],
    ),
    (
        "send_key_chord(",
        &[("src/remote_desktop.rs::press_key_chord", Gated)],
    ),
    // Portal pointer
    (
        "\"NotifyPointer",
        &[
            (
                "src/remote_desktop.rs::notify_pointer_motion_absolute",
                Gated,
            ),
            ("src/remote_desktop.rs::notify_pointer_button", Gated),
            ("src/remote_desktop.rs::notify_pointer_axis_discrete", Gated),
            ("src/diagnostics.rs::", NotInput),
        ],
    ),
    (
        "notify_pointer_",
        &[
            ("src/remote_desktop.rs::click_at", Gated),
            ("src/remote_desktop.rs::scroll_at", Gated),
            ("src/remote_desktop.rs::drag_between", Gated),
            ("src/remote_desktop.rs::press", Gated),
            // These release a held button.
            ("src/remote_desktop.rs::release", Cleanup),
            ("src/remote_desktop.rs::drop", Cleanup),
        ],
    ),
    // Portal and uinput pointer helpers
    (
        "click(",
        &[
            ("src/server.rs::click_in_scope", Gated),
            ("src/server.rs::try_abs_click", Gated),
            ("src/cli.rs::run_from_env", Gated),
            ("src/server.rs::resolve_click_target", NotInput),
        ],
    ),
    ("scroll(", &[("src/server.rs::scroll_in_scope", Gated)]),
    ("click_at(", &[("src/remote_desktop.rs::click", Gated)]),
    ("scroll_at(", &[("src/remote_desktop.rs::scroll", Gated)]),
    (
        "drag(",
        &[
            ("src/server.rs::drag_in_scope", Gated),
            ("src/server.rs::run_ydotool_drag", Gated),
        ],
    ),
    ("drag_between(", &[("src/remote_desktop.rs::drag", Gated)]),
    // uinput pointer
    (
        "VirtualDevice::builder(",
        &[("src/abs_pointer.rs::create", Gated)],
    ),
    (
        "AbsPointer::create(",
        &[
            ("src/server.rs::ensure_abs_pointer", NotInput),
            ("src/cli.rs::run_from_env", Gated),
        ],
    ),
    (
        ".abs_pointer",
        &[
            ("src/server.rs::ensure_abs_pointer", NotInput),
            ("src/server.rs::with_abs_pointer", Gated),
        ],
    ),
    (
        "with_abs_pointer(",
        &[
            ("src/server.rs::try_abs_click", Gated),
            ("src/server.rs::drag_in_scope", Gated),
        ],
    ),
    (
        ".emit(",
        &[
            ("src/abs_pointer.rs::move_to", Gated),
            ("src/abs_pointer.rs::button", Gated),
        ],
    ),
    (
        "move_to(",
        &[
            ("src/abs_pointer.rs::after_moving_to", Gated),
            ("src/abs_pointer.rs::drag", Gated),
        ],
    ),
    (".button(", &[("src/abs_pointer.rs::while_pressed", Gated)]),
    (
        "while_pressed(",
        &[
            ("src/abs_pointer.rs::click", Gated),
            ("src/abs_pointer.rs::drag", Gated),
        ],
    ),
    // AT-SPI element actions and values
    (
        "do_action(",
        &[("src/atspi_tree.rs::perform_action_on_connection", Gated)],
    ),
    (
        "set_current_value(",
        &[("src/atspi_tree.rs::set_element_value_on_connection", Gated)],
    ),
    (
        "set_text_contents(",
        &[("src/atspi_tree.rs::set_element_value_on_connection", Gated)],
    ),
    (
        "set_element_value(",
        &[("src/server.rs::set_value_in_scope", Gated)],
    ),
    (
        "perform_named_action(",
        &[("src/server.rs::click_in_scope", Gated)],
    ),
    (
        "invoke_accessibility_action(",
        &[
            ("src/server.rs::click_in_scope", Gated),
            ("src/server.rs::perform_element_action", Gated),
        ],
    ),
    (
        "perform_action_on_connection(",
        &[("src/atspi_tree.rs::perform_action_inner", Gated)],
    ),
    (
        "perform_action_inner(",
        &[
            ("src/atspi_tree.rs::perform_action", Gated),
            ("src/atspi_tree.rs::perform_named_action", Gated),
        ],
    ),
    (
        "set_element_value_on_connection(",
        &[("src/atspi_tree.rs::set_element_value", Gated)],
    ),
    (
        "perform_element_action(",
        &[("src/server.rs::perform_action", Gated)],
    ),
    // Helper programs
    (
        "\"wtype\"",
        &[
            ("src/server.rs::type_text_inner", Gated),
            (
                "src/server.rs::run_wtype_type_text_or_fallback_checked",
                Gated,
            ),
            ("src/server.rs::wtype_available", NotInput),
            (
                "src/diagnostics.rs::capability_map_with_portal_keyboard",
                NotInput,
            ),
            ("src/diagnostics.rs::input_report", NotInput),
        ],
    ),
    (
        "\"xdotool\"",
        &[
            ("src/server.rs::type_text_inner", Gated),
            ("src/server.rs::click_in_scope", Gated),
            ("src/server.rs::scroll_in_scope", Gated),
            ("src/server.rs::press_key_in_scope", Gated),
            ("src/server.rs::run_xdotool", NotInput),
            ("src/server.rs::xdotool_available", NotInput),
            (
                "src/diagnostics.rs::capability_map_with_portal_keyboard",
                NotInput,
            ),
            ("src/diagnostics.rs::input_report", NotInput),
        ],
    ),
    (
        "\"ydotool\"",
        &[
            ("src/ydotool.rs::ensure_supported", NotInput),
            ("src/ydotool.rs::probe_with", NotInput),
            ("src/server.rs::ydotool_output_error", NotInput),
            (
                "src/diagnostics.rs::capability_map_with_portal_keyboard",
                NotInput,
            ),
        ],
    ),
    ("support.executable", &[("src/server.rs::ready", Gated)]),
    (
        "YdotoolCommand::ready(",
        &[
            ("src/server.rs::run_ydotool_steps", Gated),
            ("src/server.rs::run_ydotool_drag", Gated),
            ("src/server.rs::run_ydotool_type_text", Gated),
        ],
    ),
    (
        "ydotool.run(",
        &[
            ("src/server.rs::send_ydotool_steps", Gated),
            ("src/server.rs::send_ydotool_drag", Gated),
        ],
    ),
    (
        "self.command(",
        &[
            ("src/server.rs::run", Gated),
            ("src/server.rs::release", Cleanup),
        ],
    ),
    (
        "ydotool.command(",
        &[("src/server.rs::run_ydotool_type_text", Gated)],
    ),
    (
        "send_ydotool_",
        &[
            ("src/server.rs::run_ydotool_steps", Gated),
            ("src/server.rs::run_ydotool_drag", Gated),
        ],
    ),
    (
        "run_input_program(",
        &[
            ("src/server.rs::run", Gated),
            ("src/server.rs::run_ydotool_type_text", Gated),
            ("src/server.rs::run_xdotool", Gated),
            (
                "src/server.rs::run_wtype_type_text_or_fallback_checked",
                Gated,
            ),
        ],
    ),
    (
        "run_ydotool",
        &[
            ("src/server.rs::type_text_inner", Gated),
            ("src/server.rs::press_key_in_scope", Gated),
            ("src/server.rs::click_in_scope", Gated),
            ("src/server.rs::scroll_in_scope", Gated),
            ("src/server.rs::drag_in_scope", Gated),
        ],
    ),
    (
        "run_xdotool",
        &[
            ("src/server.rs::type_text_inner", Gated),
            ("src/server.rs::run_xdotool_type_text", Gated),
            ("src/server.rs::press_key_in_scope", Gated),
            ("src/server.rs::click_in_scope", Gated),
            ("src/server.rs::scroll_in_scope", Gated),
            ("src/server.rs::run_xdotool_or_fallback", Gated),
        ],
    ),
    // The input queue. Whoever holds it can hold up every route.
    (
        ".input_operation_lock",
        &[
            ("src/server.rs::lock_input", Gated),
            ("src/server.rs::commit_snapshot", NotInput),
        ],
    ),
    // Names that no function here uses. A route that brings one lists it above.
    ("perform_action(", &[]),
    ("press_key(", &[]),
    ("set_value(", &[]),
    ("\"DoAction\"", &[]),
    ("\"SetCurrentValue\"", &[]),
    ("\"SetTextContents\"", &[]),
    ("\"dotool\"", &[]),
    ("TIOCSTI", &[]),
    ("dispatchKeyEvent", &[]),
    ("dispatchMouseEvent", &[]),
    ("insertText", &[]),
    ("\"paste-buffer\"", &[]),
    ("pixelflux::send(", &[]),
    ("pixelflux_send(", &[]),
    ("insert_text(", &[]),
    ("reis::", &[]),
    ("send-keys", &[]),
    ("send_key_state", &[]),
    ("sendshortcut", &[]),
    ("xtest_fake_input", &[]),
    ("zwp_virtual_keyboard", &[]),
];

#[test]
fn raw_input_sinks_appear_only_where_listed() {
    let listed: BTreeSet<_> = SINKS
        .iter()
        .flat_map(|(sink, sites)| sites.iter().map(|(site, _)| (*sink, site.to_string())))
        .collect();
    let found: BTreeSet<_> = rust_sources()
        .iter()
        .flat_map(|(file, source)| sink_sites(file, source))
        .collect();

    let unlisted: Vec<_> = found.difference(&listed).collect();
    assert!(
        unlisted.is_empty(),
        "input sinks or helpers outside the listed functions; send the input through \
         src/input_gate.rs and list the site here: {unlisted:#?}"
    );
    let stale: Vec<_> = listed.difference(&found).collect();
    assert!(stale.is_empty(), "listed sites that are gone: {stale:#?}");
}

#[test]
fn the_check_sees_code_but_not_definitions_comments_or_tests() {
    let source = r#"
// Command::new("ydotool")
async fn run_ydotool(args: &[String]) {}
pub(crate) async fn sneaky<T>() {
    Command::new("ydotool");
}
#[cfg(test)]
mod more_tests {
    fn fixture() {
        Command::new("wtype");
    }
}
pub(crate) mod owner_tests {
    fn fixture() {
        Command::new("wtype");
    }
}
fn after_tests() {
    Command::new("tmux").arg("paste-buffer");
    pixelflux::send(text);
    pixelflux_send(text);
    let _guard = self.input_operation_lock.lock().await;
    run_ydotool_sequence(&[]);
    portal_click(&session);
    self.perform_element_action(&params);
}
"#;
    assert_eq!(
        sink_sites("src/new.rs", source),
        [
            ("\"ydotool\"", "src/new.rs::sneaky".to_string()),
            ("\"paste-buffer\"", "src/new.rs::after_tests".to_string()),
            ("pixelflux::send(", "src/new.rs::after_tests".to_string()),
            ("pixelflux_send(", "src/new.rs::after_tests".to_string()),
            (
                ".input_operation_lock",
                "src/new.rs::after_tests".to_string(),
            ),
            ("run_ydotool", "src/new.rs::after_tests".to_string()),
            ("click(", "src/new.rs::after_tests".to_string()),
            (
                "perform_element_action(",
                "src/new.rs::after_tests".to_string(),
            ),
        ]
    );
}

/// Every use of a sink in `source`, by enclosing function. Relies on rustfmt's
/// layout: a module that starts at the margin ends with a brace at the margin.
fn sink_sites(file: &str, source: &str) -> Vec<(&'static str, String)> {
    let mut sites = Vec::new();
    let mut function = "";
    let mut in_tests = false;
    for line in source.lines() {
        if in_tests {
            in_tests = line != "}";
            continue;
        }
        if is_test_module(line) {
            in_tests = true;
            continue;
        }
        let code = line.trim_start();
        if code.starts_with("//") {
            continue;
        }
        if let Some(name) = defined_function(code) {
            function = name;
            continue;
        }
        for (sink, _) in SINKS {
            if code.contains(sink) {
                sites.push((*sink, format!("{file}::{function}")));
            }
        }
    }
    sites
}

/// `mod … tests {` at the margin, with any visibility.
fn is_test_module(line: &str) -> bool {
    let after_visibility = match line.strip_prefix("pub") {
        Some(rest) if rest.starts_with('(') => rest.split_once(") ").map_or("", |(_, rest)| rest),
        Some(rest) => rest.trim_start(),
        None => line,
    };
    after_visibility.starts_with("mod ") && line.ends_with("tests {")
}

fn defined_function(code: &str) -> Option<&str> {
    let (before, after) = code.split_once("fn ")?;
    before
        .split_whitespace()
        .all(|word| word.starts_with("pub") || ["async", "const", "unsafe"].contains(&word))
        .then(|| after.split(['(', '<']).next().unwrap())
}

fn rust_sources() -> Vec<(String, String)> {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut folders = vec![root.join("src")];
    let mut sources = Vec::new();
    while let Some(folder) = folders.pop() {
        for entry in fs::read_dir(folder).unwrap() {
            let path = entry.unwrap().path();
            let file = path.strip_prefix(root).unwrap().display().to_string();
            if path.is_dir() {
                folders.push(path);
            } else if file.ends_with(".rs") && !file.ends_with("tests.rs") {
                sources.push((file, fs::read_to_string(path).unwrap()));
            }
        }
    }
    sources
}
