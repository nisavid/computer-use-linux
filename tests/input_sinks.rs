//! Fails when a function that is not listed here uses a name in `SINKS`: a known
//! input sink, or a known helper that sends input without the gate.
//!
//! Each `type_text` route's sink takes a `Permit`, so calling one without the
//! gate does not compile. That cannot stop a new raw route, such as another
//! `Command::new("ydotool")`, or a new call to an ungated helper. This check
//! finds those whose names are in `SINKS`.
//!
//! It covers text, keys, pointer input, and element actions, in Rust source. It
//! does not cover window changes or screen capture. It matches names, not data
//! flow, so it misses:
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
//! The `Status` labels are for reviewers. The test does not check them.

use std::{collections::BTreeSet, fs, path::Path};
use Status::{Gated, NotGated, NotInput};

enum Status {
    /// Input gets here only through a `Permit`, or this is the bounded cleanup
    /// of input that did.
    Gated,
    /// Sends input without the gate. Gating a route removes or changes its row.
    NotGated,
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
            ("src/server.rs::restore_kde_clipboard_text", Gated),
            (
                "src/server.rs::restore_kde_clipboard_text_in_cleanup",
                Gated,
            ),
        ],
    ),
    (
        "restore_kde_clipboard_text",
        &[
            ("src/server.rs::run_kde_clipboard_paste_text", Gated),
            ("src/server.rs::finish_typing_cleanup", Gated),
        ],
    ),
    // Portal keyboard
    (
        "\"NotifyKeyboard",
        &[
            ("src/remote_desktop.rs::notify_keyboard_keysym", NotGated),
            ("src/remote_desktop.rs::notify_keyboard_keycode", NotGated),
            // Constants: the portal methods a report looks for.
            ("src/diagnostics.rs::", NotInput),
        ],
    ),
    (
        "notify_keyboard_",
        &[
            ("src/remote_desktop.rs::type_text_with_keysyms", Gated),
            ("src/remote_desktop.rs::press_key_chord_if", NotGated),
            ("src/remote_desktop.rs::notify_keyboard_key", NotGated),
            // Releases held keys.
            ("src/remote_desktop.rs::drop", NotGated),
        ],
    ),
    (
        "press_key_chord(",
        &[("src/server.rs::press_key", NotGated)],
    ),
    (
        "press_key_chord_if(",
        &[
            ("src/server.rs::run_kde_clipboard_paste_text", Gated),
            ("src/remote_desktop.rs::press_key_chord", NotGated),
        ],
    ),
    // Portal pointer
    (
        "\"NotifyPointer",
        &[
            (
                "src/remote_desktop.rs::notify_pointer_motion_absolute",
                NotGated,
            ),
            ("src/remote_desktop.rs::notify_pointer_button", NotGated),
            (
                "src/remote_desktop.rs::notify_pointer_axis_discrete",
                NotGated,
            ),
            ("src/diagnostics.rs::", NotInput),
        ],
    ),
    (
        "notify_pointer_",
        &[
            ("src/remote_desktop.rs::click", NotGated),
            ("src/remote_desktop.rs::scroll", NotGated),
            ("src/remote_desktop.rs::drag", NotGated),
            // Releases a held button.
            ("src/remote_desktop.rs::drop", NotGated),
        ],
    ),
    // Portal and uinput pointer helpers
    (
        "click(",
        &[
            ("src/server.rs::click", NotGated),
            ("src/server.rs::try_abs_click", NotGated),
            ("src/cli.rs::run_from_env", NotGated),
            ("src/server.rs::resolve_click_target", NotInput),
        ],
    ),
    ("scroll(", &[("src/server.rs::scroll", NotGated)]),
    ("drag(", &[("src/server.rs::drag", NotGated)]),
    // uinput pointer
    (
        "VirtualDevice::builder(",
        &[("src/abs_pointer.rs::create", NotGated)],
    ),
    (
        "AbsPointer::create(",
        &[
            ("src/server.rs::ensure_abs_pointer", NotGated),
            ("src/cli.rs::run_from_env", NotGated),
        ],
    ),
    (
        ".abs_pointer",
        &[
            ("src/server.rs::ensure_abs_pointer", NotGated),
            ("src/server.rs::try_abs_click", NotGated),
            ("src/server.rs::drag", NotGated),
        ],
    ),
    (
        ".emit(",
        &[
            ("src/abs_pointer.rs::move_to", NotGated),
            ("src/abs_pointer.rs::click", NotGated),
            ("src/abs_pointer.rs::drag", NotGated),
        ],
    ),
    (
        "move_to(",
        &[
            ("src/abs_pointer.rs::click", NotGated),
            ("src/abs_pointer.rs::drag", NotGated),
        ],
    ),
    // AT-SPI element actions and values
    (
        "do_action(",
        &[("src/atspi_tree.rs::perform_action_on_connection", NotGated)],
    ),
    (
        "set_current_value(",
        &[(
            "src/atspi_tree.rs::set_element_value_on_connection",
            NotGated,
        )],
    ),
    (
        "set_text_contents(",
        &[(
            "src/atspi_tree.rs::set_element_value_on_connection",
            NotGated,
        )],
    ),
    (
        "set_element_value(",
        &[("src/server.rs::set_value", NotGated)],
    ),
    (
        "perform_named_action(",
        &[("src/server.rs::click", NotGated)],
    ),
    (
        "invoke_accessibility_action(",
        &[
            ("src/server.rs::click", NotGated),
            ("src/server.rs::perform_element_action", NotGated),
        ],
    ),
    (
        "perform_action_on_connection(",
        &[("src/atspi_tree.rs::perform_action_inner", NotGated)],
    ),
    (
        "perform_action_inner(",
        &[
            ("src/atspi_tree.rs::perform_action", NotGated),
            ("src/atspi_tree.rs::perform_named_action", NotGated),
        ],
    ),
    (
        "set_element_value_on_connection(",
        &[("src/atspi_tree.rs::set_element_value", NotGated)],
    ),
    (
        "perform_element_action(",
        &[("src/server.rs::perform_action", NotGated)],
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
            ("src/server.rs::run_xdotool_type_text", Gated),
            ("src/server.rs::click", NotGated),
            ("src/server.rs::scroll", NotGated),
            ("src/server.rs::press_key", NotGated),
            ("src/server.rs::run_xdotool_with_timeout_checked", NotGated),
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
    (
        "support.executable",
        &[
            ("src/server.rs::run_ydotool_type_text", Gated),
            ("src/server.rs::run_ydotool", NotGated),
        ],
    ),
    (
        "run_ydotool",
        &[
            ("src/server.rs::type_text_inner", Gated),
            ("src/server.rs::press_key", NotGated),
            ("src/server.rs::click", NotGated),
            ("src/server.rs::scroll", NotGated),
            ("src/server.rs::drag", NotGated),
            ("src/server.rs::run_ydotool_sequence", NotGated),
            ("src/server.rs::run_ydotool_drag", NotGated),
        ],
    ),
    (
        "run_xdotool",
        &[
            ("src/server.rs::type_text_inner", Gated),
            ("src/server.rs::run_xdotool_type_text", Gated),
            ("src/server.rs::press_key", NotGated),
            ("src/server.rs::click", NotGated),
            ("src/server.rs::scroll", NotGated),
            ("src/server.rs::run_xdotool", NotGated),
            ("src/server.rs::run_xdotool_with_timeout", NotGated),
            ("src/server.rs::run_xdotool_or_fallback", NotGated),
            (
                "src/server.rs::run_xdotool_or_fallback_with_timeout",
                NotGated,
            ),
            (
                "src/server.rs::run_xdotool_or_fallback_with_timeout_checked",
                NotGated,
            ),
            ("src/server.rs::run_xdotool_pointer_or_fallback", NotGated),
            (
                "src/server.rs::run_xdotool_pointer_or_fallback_with_timeout",
                NotGated,
            ),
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
        "input sinks or ungated helpers outside the listed functions; send the input through \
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
fn after_tests() {
    run_ydotool_sequence(&[]);
    portal_click(&session);
    self.perform_element_action(&params);
}
"#;
    assert_eq!(
        sink_sites("src/new.rs", source),
        [
            ("\"ydotool\"", "src/new.rs::sneaky".to_string()),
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
        if line.starts_with("mod ") && line.ends_with("tests {") {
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
