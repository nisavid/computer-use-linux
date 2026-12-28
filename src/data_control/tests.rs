use super::fake_compositor::{copied, FakeCompositor, Protocols};
use super::*;
use std::{io::Read, path::Path};

/// Longer than anything here should take.
const WAIT: Duration = Duration::from_secs(5);
/// For a wait that is expected to run out.
const SHORT: Duration = Duration::from_millis(100);
const LIMIT: usize = 16 * 1024 * 1024;
const EACH: [Protocols; 2] = [Protocols::Ext, Protocols::Wlr];

fn soon() -> Instant {
    Instant::now() + WAIT
}

fn open(compositor: &FakeCompositor) -> Clipboard {
    Clipboard::open(compositor.connect(), soon()).unwrap()
}

fn formats(formats: &[(&str, &[u8])]) -> Vec<Format> {
    let format = |(mime_type, bytes): &(&str, &[u8])| Format {
        mime_type: mime_type.to_string(),
        bytes: bytes.to_vec(),
    };
    formats.iter().map(format).collect()
}

fn read_all(mut file: File) -> Vec<u8> {
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).unwrap();
    bytes
}

/// More than a pipe holds, so the reader must keep up.
fn image() -> Vec<u8> {
    (0..300_000u32).map(|index| index as u8).collect()
}

#[test]
fn prefers_the_current_protocol() {
    for (protocols, bound) in [
        (Protocols::Both, "Ext"),
        (Protocols::Ext, "Ext"),
        (Protocols::Wlr, "Wlr"),
    ] {
        let compositor = FakeCompositor::start(protocols);
        let _clipboard = open(&compositor);
        assert_eq!(compositor.bound(), [bound]);
    }
}

#[test]
fn a_compositor_without_either_protocol_is_a_clear_error() {
    let compositor = FakeCompositor::start(Protocols::Neither);
    let error = Clipboard::open(compositor.connect(), soon()).err().unwrap();
    let error = format!("{error:#}");
    assert!(error.contains("ext-data-control-v1"), "{error}");
    assert!(error.contains("wlr-data-control-unstable-v1"), "{error}");
}

#[test]
fn a_frozen_compositor_does_not_hold_up_the_caller() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let stream = compositor.connect();
    compositor.freeze();
    let started = Instant::now();
    assert!(Clipboard::open(stream, started + SHORT).is_err());
    assert!(started.elapsed() < WAIT);

    compositor.thaw();
    let mut clipboard = open(&compositor);
    compositor.freeze();
    assert!(clipboard.read(LIMIT, Instant::now() + SHORT).is_err());
}

#[test]
fn reads_every_format_in_the_offered_order() {
    let image = image();
    let contents: &[(&str, &[u8])] = &[
        ("text/plain;charset=utf-8", "naïve".as_bytes()),
        ("text/html", b"<b>x</b>"),
        ("image/png", &image),
        ("x-example-mark", b"secret"),
        ("application/x-empty", b""),
    ];
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        compositor.copy(copied(contents));
        let read = open(&compositor).read(LIMIT, soon()).unwrap();
        assert_eq!(read, formats(contents));
    }
}

#[test]
fn a_format_that_is_offered_twice_is_read_once() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"a"), ("text/plain", b"a")]));
    let read = open(&compositor).read(LIMIT, soon()).unwrap();
    assert_eq!(read, formats(&[("text/plain", b"a")]));
}

#[test]
fn an_empty_clipboard_reads_as_no_formats() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        assert_eq!(open(&compositor).read(LIMIT, soon()).unwrap(), []);
        compositor.copy(copied(&[("text/plain", b"a")]));
        let mut clipboard = open(&compositor);
        compositor.clear();
        assert_eq!(clipboard.read(LIMIT, soon()).unwrap(), []);
    }
}

#[test]
fn the_size_limit_covers_all_formats_together() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"abc"), ("text/html", b"defg")]));
    let mut clipboard = open(&compositor);
    assert_eq!(clipboard.read(7, soon()).unwrap().len(), 2);
    let error = clipboard.read(6, soon()).unwrap_err();
    assert!(format!("{error:#}").contains("size limit"), "{error:#}");
}

#[test]
fn a_copy_made_during_a_read_is_read_instead() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        compositor.copy(copied(&[
            ("text/plain", b"old text"),
            ("text/html", b"old"),
        ]));
        compositor.copy_during_next_read(copied(&[("text/plain", b"new text")]));
        let read = open(&compositor).read(LIMIT, soon()).unwrap();
        assert_eq!(read, formats(&[("text/plain", b"new text")]));
    }
}

#[test]
fn an_owner_that_does_not_answer_ends_the_read_at_the_deadline() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"a")]));
    compositor.stick_owner();
    let started = Instant::now();
    let error = open(&compositor).read(LIMIT, started + SHORT).unwrap_err();
    assert!(format!("{error:#}").contains("in time"), "{error:#}");
    assert!(started.elapsed() < WAIT);
}

#[test]
fn old_offers_and_the_primary_selection_are_dropped() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let mut clipboard = open(&compositor);
        for _ in 0..5 {
            compositor.copy(copied(&[("text/plain", b"a")]));
        }
        clipboard.read(LIMIT, soon()).unwrap();
        clipboard.roundtrip(soon()).unwrap();
        assert_eq!(compositor.live_offers(), 1);
    }
}

// The reads in the tests below block the runtime's only thread, so they also
// show that an offer is served while the caller is busy.

#[tokio::test]
async fn an_offer_serves_every_format_and_reports_each_use() {
    let image = image();
    let contents: &[(&str, &[u8])] = &[
        ("x-example-mark", b"secret"),
        ("text/plain", b"typed"),
        ("image/png", &image),
    ];
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let before = Instant::now();
        let mut offer = open(&compositor).offer(formats(contents)).unwrap();
        compositor.wait_for_mime_types(&["x-example-mark", "text/plain", "image/png"]);
        assert_eq!(offer.status().formats, vec![FormatUse::default(); 3]);

        assert_eq!(read_all(compositor.request("x-example-mark")), b"secret");
        let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
        let status = status.await.unwrap();
        let mark = &status.formats[0];
        assert_eq!((mark.requested, mark.failed), (1, 0));
        assert!(before <= offer.offered_at());
        assert!(offer.offered_at() <= mark.first_requested.unwrap());
        assert!(mark.first_requested <= mark.last_delivered);
        assert_eq!(status.formats[1], FormatUse::default());

        for _ in 0..2 {
            assert_eq!(read_all(compositor.request("text/plain")), b"typed");
        }
        assert_eq!(read_all(compositor.request("image/png")), image);
        let status = offer.wait_until(WAIT, |status| status.formats[2].delivered == 1);
        assert_eq!(status.await.unwrap().formats[1].delivered, 2);
        assert!(offer.is_current());
    }
}

#[tokio::test]
async fn another_client_reads_an_offer_back() {
    let contents: &[(&str, &[u8])] = &[("text/plain", b"typed"), ("x-example-mark", b"secret")];
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let _offer = open(&compositor).offer(formats(contents)).unwrap();
        compositor.wait_for_mime_types(&["text/plain", "x-example-mark"]);
        let read = open(&compositor).read(LIMIT, soon()).unwrap();
        assert_eq!(read, formats(contents));
    }
}

#[tokio::test]
async fn a_slow_reader_is_not_delivered_and_holds_up_nobody() {
    let image = image();
    let contents: &[(&str, &[u8])] = &[("image/png", &image), ("text/plain", b"typed")];
    let compositor = FakeCompositor::start(Protocols::Ext);
    let mut offer = open(&compositor).offer(formats(contents)).unwrap();
    compositor.wait_for_mime_types(&["image/png", "text/plain"]);

    let slow = compositor.request("image/png");
    let status = offer.wait_until(WAIT, |status| status.formats[0].requested == 1);
    status.await.unwrap();
    assert_eq!(read_all(compositor.request("text/plain")), b"typed");
    let status = offer.wait_until(WAIT, |status| status.formats[1].delivered == 1);
    let status = status.await.unwrap();
    assert_eq!(
        (status.formats[0].delivered, status.formats[0].failed),
        (0, 0)
    );

    assert_eq!(read_all(slow), image);
    let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
    status.await.unwrap();
}

#[tokio::test]
async fn a_reader_that_leaves_or_stalls_is_a_failed_delivery() {
    let image = image();
    let compositor = FakeCompositor::start(Protocols::Ext);
    let offer = open(&compositor).offer(formats(&[("image/png", &image)]));
    let mut offer = offer.unwrap();
    compositor.wait_for_mime_types(&["image/png"]);

    drop(compositor.request("image/png"));
    let status = offer.wait_until(WAIT, |status| status.formats[0].failed == 1);
    status.await.unwrap();

    let _stalled = compositor.request("image/png");
    let status = offer.wait_until(STALLED_READER + WAIT, |status| {
        status.formats[0].failed == 2
    });
    let status = status.await.unwrap();
    assert_eq!(
        (status.formats[0].requested, status.formats[0].delivered),
        (2, 0)
    );
    assert!(offer.is_current());
}

#[tokio::test]
async fn an_unknown_format_is_answered_with_nothing() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]));
    let offer = offer.unwrap();
    compositor.wait_for_mime_types(&["text/plain"]);
    assert_eq!(read_all(compositor.request("text/html")), b"");
    assert_eq!(offer.status().formats, [FormatUse::default()]);
}

#[tokio::test]
async fn a_newer_copy_ends_the_offer() {
    let image = image();
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let offer = open(&compositor).offer(formats(&[("image/png", &image)]));
        let mut offer = offer.unwrap();
        compositor.wait_for_mime_types(&["image/png"]);
        let started = compositor.request("image/png");
        assert!(offer.check_current(WAIT).await.unwrap());

        compositor.copy(copied(&[("text/plain", b"newer")]));
        assert!(!offer.check_current(WAIT).await.unwrap());
        assert_eq!(offer.status().end, Some(OfferEnd::Replaced));
        assert!(!offer.is_current());
        // A reader that had already started still gets everything.
        assert_eq!(read_all(started), image);
        // The copy is not disturbed.
        compositor.wait_for_mime_types(&["text/plain"]);
        assert!(!offer.check_current(WAIT).await.unwrap());
    }
}

#[tokio::test]
async fn a_newer_offer_replaces_an_older_one() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let older = open(&compositor).offer(formats(&[("text/plain", b"older")]));
    let mut older = older.unwrap();
    assert!(older.check_current(WAIT).await.unwrap());
    let newer = open(&compositor).offer(formats(&[("text/plain", b"newer")]));
    let mut newer = newer.unwrap();
    assert!(newer.check_current(WAIT).await.unwrap());
    let status = older.wait_until(WAIT, |_| false).await.unwrap();
    assert_eq!(status.end, Some(OfferEnd::Replaced));
    drop(older);
    assert!(newer.check_current(WAIT).await.unwrap());
}

#[tokio::test]
async fn a_frozen_compositor_leaves_the_check_unanswered() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]));
    let mut offer = offer.unwrap();
    assert!(offer.check_current(WAIT).await.unwrap());
    compositor.freeze();
    assert!(offer.check_current(SHORT).await.is_err());
    // The late answer to that check is not taken for the next one's.
    compositor.copy(copied(&[("text/plain", b"newer")]));
    compositor.thaw();
    assert!(!offer.check_current(WAIT).await.unwrap());
}

#[tokio::test]
async fn a_dropped_offer_empties_the_clipboard() {
    let image = image();
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let offer = open(&compositor).offer(formats(&[("image/png", &image)]));
        let offer = offer.unwrap();
        compositor.wait_for_mime_types(&["image/png"]);
        let started = compositor.request("image/png");
        let mut offer = offer;
        let status = offer.wait_until(WAIT, |status| status.formats[0].requested == 1);
        status.await.unwrap();
        drop(offer);
        compositor.wait_for_mime_types(&[]);
        assert_eq!(read_all(started), image);
    }
}

#[tokio::test]
async fn a_lost_compositor_ends_the_offer() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]));
        let mut offer = offer.unwrap();
        assert!(offer.check_current(WAIT).await.unwrap());
        compositor.finish_devices();
        let status = offer.wait_until(WAIT, |_| false).await.unwrap();
        assert!(matches!(status.end, Some(OfferEnd::Lost(_))), "{status:?}");

        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]));
        let mut offer = offer.unwrap();
        assert!(offer.check_current(WAIT).await.unwrap());
        drop(compositor);
        let status = offer.wait_until(WAIT, |_| false).await.unwrap();
        assert!(matches!(status.end, Some(OfferEnd::Lost(_))), "{status:?}");
        assert!(!offer.check_current(WAIT).await.unwrap());
    }
}

#[test]
fn an_unusable_offer_is_refused_and_leaves_the_clipboard_alone() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"old")]));
    let long = "x".repeat(MAX_MIME_TYPE_BYTES + 1);
    for mime_type in ["", "text\0plain", &long] {
        let clipboard = open(&compositor);
        assert!(clipboard.offer(formats(&[(mime_type, b"x")])).is_err());
    }
    assert!(open(&compositor).offer(Vec::new()).is_err());
    let read = open(&compositor).read(LIMIT, soon()).unwrap();
    assert_eq!(read, formats(&[("text/plain", b"old")]));
}

#[test]
fn debug_output_leaves_out_the_contents() {
    let text = format!("{:?}", formats(&[("text/plain", b"typed")]));
    assert!(text.contains("text/plain") && text.contains('5'), "{text}");
    assert!(!text.contains("typed") && !text.contains("116"), "{text}");
}

#[test]
fn finds_the_wayland_socket() {
    let path = |display: Option<&str>, runtime_dir: Option<&str>| {
        io::socket_path(display.map(Into::into), runtime_dir.map(Into::into))
    };
    assert_eq!(
        path(Some("wayland-1"), Some("/run/user/1")).unwrap(),
        Path::new("/run/user/1/wayland-1")
    );
    assert_eq!(path(Some("/x/w"), None).unwrap(), Path::new("/x/w"));
    assert!(path(None, Some("/run/user/1")).is_err());
    assert!(path(Some("wayland-1"), None).is_err());
    assert!(path(Some("wayland-1"), Some("run")).is_err());
}
