mod abs_pointer;
mod accessibility_guard;
mod atspi;
mod atspi_transport;
#[path = "atspi_tree.rs"]
mod atspi_tree_impl;
mod cli;
/// Public only so that tests can use it with the built program.
#[doc(hidden)]
pub mod clipboard_helper;
mod command_runner;
mod cosmic_helper;
// So far only the clipboard helper uses it, and not all of it. The KDE paste
// route will use the rest (#130).
#[expect(dead_code)]
mod data_control;
#[path = "diagnostics.rs"]
mod diagnostics_impl;
mod gnome_extension;
mod identity;
mod input_gate;
mod remote_desktop;
#[path = "screenshot.rs"]
mod screenshot_impl;
mod server;
mod terminal;
mod unanswered_edits;
mod windowing;
mod windows;
mod x11_display;
mod ydotool;

pub mod atspi_tree {
    pub(crate) use crate::atspi_tree_impl::{
        check_edit, focused_element_summary_in_app, list_accessible_apps, object_ref_owner_pid,
        perform_action, perform_named_action, probe_focused_element, set_element_value,
        snapshot_accessibility_tree, snapshot_limits, AccessibleAppSummary, FocusProbe,
        FocusedElementSummary, ValueSetInvocation,
    };
    pub use crate::atspi_tree_impl::{
        snapshot_tree, AccessibilityAction, AccessibilityNode, AccessibilityText,
        AccessibilityTextSelection, AccessibilityValue, Bounds,
    };
}

pub mod diagnostics {
    pub use crate::diagnostics_impl::{
        doctor_report, hydrate_session_bus_env, AccessibilityReport, CapabilityMap, Check,
        DoctorReport, InputReport, PlatformReport, PortalReport, PreferredBackends,
        ReadinessReport, WindowingReport,
    };
    pub(crate) use crate::diagnostics_impl::{
        setup_accessibility_report, wtype_compatible_wayland_desktop, SetupReport,
    };
}

pub mod screenshot {
    pub(crate) use crate::screenshot_impl::{
        capture_screenshot, prepare_screenshot_payload, ScreenshotCapture, ScreenshotOutputFormat,
        ScreenshotPayloadOptions, MAX_SCREENSHOT_DECODED_BYTES, MAX_SCREENSHOT_SOURCE_PIXELS,
    };
    pub use crate::screenshot_impl::{capture_screenshot_raw, RawScreenshotCapture};
}

#[doc(hidden)]
pub async fn run_cli_from_env() -> anyhow::Result<()> {
    cli::run_from_env().await
}
