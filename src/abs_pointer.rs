//! Direct uinput **absolute** pointer.
//!
//! ydotool's virtual device is relative-only (`EV=7`: SYN|KEY|REL), so its
//! `--absolute` is faked as "pin-to-corner + relative move", which the
//! compositor then distorts with pointer acceleration and fractional display
//! scaling — clicks land in the wrong place on multi-monitor / HiDPI setups.
//!
//! Here we create our own uinput device that exposes a true `ABS_X`/`ABS_Y`
//! axis whose range equals the **logical desktop size** (the same coordinate
//! space the portal screenshot reports). The compositor maps an absolute
//! device's axis range across the whole logical layout, so `ABS(x, y)` lands at
//! screenshot pixel `(x, y)` regardless of scaling — and with no approval
//! dialog (we already hold `/dev/uinput` access).

use std::{io, thread::sleep, time::Duration};

use anyhow::{anyhow, Context, Result};
use evdev::{
    uinput::VirtualDevice, AbsInfo, AbsoluteAxisCode, AttributeSet, EventType, InputEvent, KeyCode,
    PropType, UinputAbsSetup,
};

use crate::input_gate::{Attempt, Dispatch};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[must_use = "pointer input may be clamped; inspect requested and emitted coordinates"]
pub(crate) struct PointerLanding {
    pub(crate) requested: (i32, i32),
    pub(crate) emitted: (i32, i32),
}

#[derive(Clone, Copy)]
struct AbsPointerGeometry {
    max_x: i32,
    max_y: i32,
}

impl AbsPointerGeometry {
    fn from_dimensions(width: i32, height: i32) -> Self {
        Self {
            max_x: width.max(1).saturating_sub(1),
            max_y: height.max(1).saturating_sub(1),
        }
    }

    fn axis_maxima(self) -> (i32, i32) {
        (self.max_x, self.max_y)
    }

    fn clamp_coordinates(self, x: i32, y: i32) -> (i32, i32) {
        (x.clamp(0, self.max_x), y.clamp(0, self.max_y))
    }

    fn landing_for(self, x: i32, y: i32) -> PointerLanding {
        PointerLanding {
            requested: (x, y),
            emitted: self.clamp_coordinates(x, y),
        }
    }
}

/// Where pointer events go: the uinput device, or a recorder in tests.
pub(crate) trait EventSink {
    fn emit(&mut self, events: &[InputEvent]) -> io::Result<()>;
}

impl EventSink for VirtualDevice {
    fn emit(&mut self, events: &[InputEvent]) -> io::Result<()> {
        VirtualDevice::emit(self, events)
    }
}

pub(crate) struct AbsPointer<D = VirtualDevice> {
    device: D,
    geometry: AbsPointerGeometry,
}

impl AbsPointer {
    /// Create the absolute pointer sized to the logical desktop `width`×`height`
    /// (the portal screenshot dimensions). Blocks ~`settle` ms so libinput picks
    /// the device up before the first event.
    pub(crate) fn create(width: i32, height: i32) -> Result<Self> {
        let geometry = AbsPointerGeometry::from_dimensions(width, height);
        let (max_x, max_y) = geometry.axis_maxima();
        // value, min, max, fuzz, flat, resolution. resolution=1 unit/px.
        let abs_x =
            UinputAbsSetup::new(AbsoluteAxisCode::ABS_X, AbsInfo::new(0, 0, max_x, 0, 0, 1));
        let abs_y =
            UinputAbsSetup::new(AbsoluteAxisCode::ABS_Y, AbsInfo::new(0, 0, max_y, 0, 0, 1));
        let keys =
            AttributeSet::from_iter([KeyCode::BTN_LEFT, KeyCode::BTN_RIGHT, KeyCode::BTN_MIDDLE]);
        // INPUT_PROP_DIRECT marks the device as a direct (absolute) pointer so
        // libinput maps its axes to screen coordinates rather than treating it
        // as a relative touchpad.
        let props = AttributeSet::from_iter([PropType::DIRECT]);

        let device = VirtualDevice::builder()
            .context("uinput builder (is /dev/uinput writable?)")?
            .name("computer-use-linux absolute pointer")
            .with_properties(&props)?
            .with_absolute_axis(&abs_x)?
            .with_absolute_axis(&abs_y)?
            .with_keys(&keys)?
            .build()
            .context("failed to create uinput absolute pointer device")?;

        // Give udev/libinput time to enumerate the new device.
        sleep(Duration::from_millis(500));

        Ok(Self { device, geometry })
    }
}

impl<D: EventSink> AbsPointer<D> {
    /// Move the pointer to absolute logical coordinates `(x, y)` and report
    /// both the requested point and the values emitted after edge clamping.
    fn move_to(&mut self, x: i32, y: i32) -> Result<PointerLanding> {
        let landing = self.geometry.landing_for(x, y);
        let (emitted_x, emitted_y) = landing.emitted;
        self.device
            .emit(&[
                InputEvent::new_now(EventType::ABSOLUTE.0, AbsoluteAxisCode::ABS_X.0, emitted_x),
                InputEvent::new_now(EventType::ABSOLUTE.0, AbsoluteAxisCode::ABS_Y.0, emitted_y),
            ])
            .context("failed to emit absolute motion")?;
        Ok(landing)
    }

    fn button(&mut self, button: PointerButton, value: i32) -> Result<()> {
        self.device
            .emit(&[InputEvent::new_now(
                EventType::KEY.0,
                button.key_code(),
                value,
            )])
            .context("failed to emit a pointer button event")
    }

    /// Hold `button` while `held` runs. The button is released whatever comes
    /// of the press and of `held`; a release of a button that is up does
    /// nothing. When the release fails, the error says that the button may
    /// still be down.
    fn while_pressed(
        &mut self,
        button: PointerButton,
        held: impl FnOnce(&mut Self) -> Result<()>,
    ) -> Result<()> {
        let result = self.button(button, 1).and_then(|()| held(self));
        let Err(release_error) = self.button(button, 0) else {
            return result;
        };
        Err(match result {
            Ok(()) => anyhow!(
                "a button may still be held down, because releasing it failed: {release_error:#}"
            ),
            Err(error) => anyhow!(
                "{error:#}; a button may still be held down, because releasing it also failed: {release_error:#}"
            ),
        })
    }

    /// Move to `(x, y)` then press+release `button` `count` times. Blocks, and
    /// stops between clicks when `dispatch` does.
    pub(crate) fn click(
        &mut self,
        x: i32,
        y: i32,
        button: PointerButton,
        count: u32,
        dispatch: Dispatch,
    ) -> Attempt<PointerLanding> {
        self.after_moving_to((x, y), dispatch, |pointer, dispatch, landing| {
            sleep(Duration::from_millis(30));
            for _ in 0..count.max(1) {
                dispatch.checkpoint()?;
                pointer.while_pressed(button, |_| {
                    sleep(Duration::from_millis(30));
                    Ok(())
                })?;
                sleep(Duration::from_millis(40));
            }
            Ok(landing)
        })
    }

    /// Press at `(start)`, move to `(end)`, release — a drag with `button`.
    /// Blocks. When `dispatch` stops with the button held, it is released
    /// without moving to `end`.
    pub(crate) fn drag(
        &mut self,
        start: (i32, i32),
        end: (i32, i32),
        button: PointerButton,
        dispatch: Dispatch,
    ) -> Attempt<()> {
        // Drag currently reports backend success only; retain the landing
        // values explicitly so their intentional omission stays visible.
        self.after_moving_to(start, dispatch, |pointer, dispatch, _start_landing| {
            sleep(Duration::from_millis(30));
            dispatch.checkpoint()?;
            pointer.while_pressed(button, |pointer| {
                sleep(Duration::from_millis(40));
                dispatch.checkpoint()?;
                let _end_landing = pointer.move_to(end.0, end.1)?;
                sleep(Duration::from_millis(40));
                Ok(())
            })
        })
    }

    /// The device refusing the first motion proves that nothing was sent. Any
    /// later failure is final: another backend must not repeat the input.
    fn after_moving_to<T>(
        &mut self,
        (x, y): (i32, i32),
        dispatch: Dispatch,
        rest: impl FnOnce(&mut Self, &Dispatch, PointerLanding) -> Result<T>,
    ) -> Attempt<T> {
        if let Err(stopped) = dispatch.check_step() {
            return Attempt::Failed(stopped.to_string());
        }
        let Ok(landing) = self.move_to(x, y) else {
            return Attempt::Unsent(dispatch.unsent());
        };
        match rest(self, &dispatch, landing) {
            Ok(done) => Attempt::Sent(done),
            Err(error) => Attempt::Failed(format!("{error:#}")),
        }
    }
}

/// Pointer buttons we can synthesize.
#[derive(Clone, Copy, Debug)]
pub(crate) enum PointerButton {
    Left,
    Right,
    Middle,
}

impl PointerButton {
    pub(crate) fn from_name(name: Option<&str>) -> Option<Self> {
        match name.unwrap_or("left").to_ascii_lowercase().as_str() {
            "left" => Some(Self::Left),
            "right" => Some(Self::Right),
            "middle" => Some(Self::Middle),
            _ => None,
        }
    }

    fn key_code(self) -> u16 {
        match self {
            Self::Left => KeyCode::BTN_LEFT.0,
            Self::Right => KeyCode::BTN_RIGHT.0,
            Self::Middle => KeyCode::BTN_MIDDLE.0,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::input_gate::{testing::scope, CallScope, Target};

    /// Records button events and motions. `fail_at` fails that event, and
    /// `stop_at` cancels the call after it.
    #[derive(Default)]
    struct Recorder {
        events: Vec<(u16, i32)>,
        fail_at: Option<usize>,
        stop_at: Option<(usize, CallScope)>,
    }

    impl EventSink for Recorder {
        fn emit(&mut self, events: &[InputEvent]) -> io::Result<()> {
            let index = self.events.len();
            self.events.push((events[0].code(), events[0].value()));
            if let Some((_, scope)) = self.stop_at.as_ref().filter(|(at, _)| *at == index) {
                drop(scope.cancel_on_drop());
            }
            if self.fail_at == Some(index) {
                return Err(io::Error::other("fixture device error"));
            }
            Ok(())
        }
    }

    const LEFT: u16 = KeyCode::BTN_LEFT.0;
    const MOVE: u16 = AbsoluteAxisCode::ABS_X.0;

    async fn run<T>(
        fail_at: Option<usize>,
        stop_at: Option<usize>,
        input: impl FnOnce(&mut AbsPointer<Recorder>, Dispatch) -> Attempt<T>,
    ) -> (Vec<(u16, i32)>, Attempt<T>) {
        let scope = scope();
        let mut pointer = AbsPointer {
            device: Recorder {
                events: Vec::new(),
                fail_at,
                stop_at: stop_at.map(|at| (at, scope.clone())),
            },
            geometry: AbsPointerGeometry::from_dimensions(100, 100),
        };
        let permit = scope.permit(scope.admit_action(), Target::Unnamed);
        let attempt = input(&mut pointer, permit.commit().await.unwrap());
        (pointer.device.events, attempt)
    }

    fn drag(pointer: &mut AbsPointer<Recorder>, dispatch: Dispatch) -> Attempt<()> {
        pointer.drag((1, 1), (9, 9), PointerButton::Left, dispatch)
    }

    fn double_click(
        pointer: &mut AbsPointer<Recorder>,
        dispatch: Dispatch,
    ) -> Attempt<PointerLanding> {
        pointer.click(1, 1, PointerButton::Left, 2, dispatch)
    }

    #[tokio::test]
    async fn a_drag_that_stops_or_fails_while_pressed_releases_the_button() {
        let (events, attempt) = run(None, None, drag).await;
        assert!(matches!(attempt, Attempt::Sent(())));
        assert_eq!(events, [(MOVE, 1), (LEFT, 1), (MOVE, 9), (LEFT, 0)]);

        // Cancelled once pressed: no motion to the end point.
        let (events, attempt) = run(None, Some(1), drag).await;
        assert!(matches!(attempt, Attempt::Failed(message) if message.contains("partial")));
        assert_eq!(events, [(MOVE, 1), (LEFT, 1), (LEFT, 0)]);

        // A press whose write failed may still have landed.
        let (events, attempt) = run(Some(1), None, drag).await;
        assert!(matches!(attempt, Attempt::Failed(_)));
        assert_eq!(events, [(MOVE, 1), (LEFT, 1), (LEFT, 0)]);
    }

    #[tokio::test]
    async fn a_failed_release_says_that_the_button_may_still_be_held() {
        const HELD: &str = "a button may still be held down";

        // The first error stays in front.
        let (events, attempt) = run(Some(2), Some(1), drag).await;
        assert_eq!(events, [(MOVE, 1), (LEFT, 1), (LEFT, 0)]);
        let Attempt::Failed(message) = attempt else {
            panic!("a cancelled drag did not fail");
        };
        let first = message.find("partial").expect("the first error is missing");
        assert!(first < message.find(HELD).expect("no warning"), "{message}");

        // Only the release fails.
        let (_, attempt) = run(Some(3), None, drag).await;
        assert!(matches!(attempt, Attempt::Failed(message) if message.starts_with(HELD)));
        let (events, attempt) = run(Some(2), None, double_click).await;
        assert!(matches!(attempt, Attempt::Failed(message) if message.starts_with(HELD)));
        assert_eq!(events, [(MOVE, 1), (LEFT, 1), (LEFT, 0)]);

        // A failure whose release works carries no warning.
        let (_, attempt) = run(Some(1), None, drag).await;
        assert!(matches!(attempt, Attempt::Failed(message) if !message.contains(HELD)));
    }

    #[tokio::test]
    async fn a_cancelled_double_click_stops_after_the_first_click() {
        let (events, attempt) = run(None, Some(1), double_click).await;
        assert!(matches!(attempt, Attempt::Failed(_)));
        assert_eq!(events, [(MOVE, 1), (LEFT, 1), (LEFT, 0)]);
    }

    #[tokio::test]
    async fn only_a_refused_first_motion_hands_the_permit_back() {
        let (events, attempt) = run(Some(0), None, double_click).await;
        assert!(matches!(attempt, Attempt::Unsent(_)));
        assert_eq!(events.len(), 1);
    }

    #[test]
    fn axis_range_ends_at_last_desktop_pixel() {
        let geometry = AbsPointerGeometry::from_dimensions(1920, 1080);

        assert_eq!(geometry.axis_maxima(), (1919, 1079));
    }

    #[test]
    fn pointer_landing_preserves_the_request_and_emitted_coordinates() {
        let geometry = AbsPointerGeometry::from_dimensions(1920, 1080);

        for (requested, emitted) in [
            ((640, 480), (640, 480)),
            ((1920, 1080), (1919, 1079)),
            ((-1, -1), (0, 0)),
            ((i32::MAX, i32::MAX), (1919, 1079)),
        ] {
            let landing = geometry.landing_for(requested.0, requested.1);
            assert_eq!(landing.requested, requested);
            assert_eq!(landing.emitted, emitted);
        }
    }

    #[test]
    fn unsupported_buttons_fall_through_to_other_backends() {
        assert!(matches!(
            PointerButton::from_name(None),
            Some(PointerButton::Left)
        ));
        assert!(matches!(
            PointerButton::from_name(Some("right")),
            Some(PointerButton::Right)
        ));
        assert!(matches!(
            PointerButton::from_name(Some("middle")),
            Some(PointerButton::Middle)
        ));

        for button in ["side", "extra", "forward", "back"] {
            assert!(
                PointerButton::from_name(Some(button)).is_none(),
                "{button} must fall through instead of becoming a left click"
            );
        }
    }
}
