use super::fake_compositor::{copied, FakeCompositor, Protocols, ONLY_REPLACE_EMPTY};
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
fn only_so_many_format_names_are_kept() {
    let names: Vec<_> = (0..1000).map(|n| format!("x-example/{n}")).collect();
    let copy = |count| names[..count].iter().map(|name| (name.clone(), Vec::new()));
    let compositor = FakeCompositor::start(Protocols::Ext);
    let mut clipboard = open(&compositor);
    compositor.copy(copy(MAX_FORMATS).collect());
    assert_eq!(clipboard.read(LIMIT, soon()).unwrap().len(), MAX_FORMATS);

    compositor.copy(copy(names.len()).collect());
    let error = clipboard.read(LIMIT, soon()).unwrap_err();
    assert!(format!("{error:#}").contains("64 formats"), "{error:#}");
    let (_, kept) = clipboard.state.selection.as_ref().unwrap();
    assert!(kept.names.len() <= MAX_FORMATS, "{}", kept.names.len());
}

/// Klipper's note to KWin is not part of what the user copied, and KWin would
/// refuse to take it back.
#[test]
fn a_note_for_the_compositor_is_not_read() {
    let text: (String, Vec<u8>) = ("text/plain".into(), b"old".into());
    let note = || (ONLY_REPLACE_EMPTY.to_string(), b"1".to_vec());
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let mut clipboard = open(&compositor);
        // It counts neither towards the size,
        compositor.copy(vec![note(), text.clone()]);
        let read = clipboard.read(3, soon()).unwrap();
        assert_eq!(read, formats(&[("text/plain", b"old")]));
        // nor towards the number of formats,
        let names = (0..MAX_FORMATS).map(|n| (format!("x-example/{n}"), Vec::new()));
        compositor.copy(names.chain([note()]).collect());
        let read = clipboard.read(LIMIT, soon()).unwrap();
        assert_eq!(read.len(), MAX_FORMATS);
        // and without anything else the clipboard is as good as empty.
        compositor.copy(vec![note()]);
        assert_eq!(clipboard.read(LIMIT, soon()).unwrap(), []);
        assert_eq!(clipboard.mime_types(soon()).unwrap(), [""; 0]);
        // An owner that does not answer for it holds up nothing.
        compositor.stick_owner_for(ONLY_REPLACE_EMPTY);
        compositor.copy(vec![text.clone(), note()]);
        assert_eq!(clipboard.read(LIMIT, soon()).unwrap().len(), 1);
        assert!(!compositor.received().contains(&note().0));
    }
}

/// These are requests to the X11 owner of a selection, not formats of it.
#[test]
fn x11_protocol_names_are_never_requested() {
    let names = [
        "SAVE_TARGETS",
        "TARGETS",
        "MULTIPLE",
        "TIMESTAMP",
        "DELETE",
        "INSERT_SELECTION",
        "INSERT_PROPERTY",
    ];
    let text: &[(&str, &[u8])] = &[("text/html", b"<b>x</b>"), ("text/plain", b"x")];
    let picture: &[(&str, &[u8])] = &[("image/png", b"png"), ("image/jpeg", b"jpeg")];
    for protocols in EACH {
        for contents in [text, picture] {
            for name in names {
                let compositor = FakeCompositor::start(protocols);
                compositor.block_owner_at(name);
                let offered = [&[(name, b"".as_slice())], contents].concat();
                compositor.copy(copied(&offered));
                let read = open(&compositor).read(LIMIT, soon()).unwrap();
                assert_eq!(read, formats(contents), "{name}");
                assert_eq!(compositor.received().len(), contents.len(), "{name}");
            }
        }
        // They do not count, and without anything else there is nothing to save.
        let compositor = FakeCompositor::start(protocols);
        let mut clipboard = open(&compositor);
        let many = (0..MAX_FORMATS).map(|n| format!("x-example/{n}"));
        let many = many.chain(names.map(String::from));
        compositor.copy(many.map(|name| (name, Vec::new())).collect());
        assert_eq!(clipboard.read(LIMIT, soon()).unwrap().len(), MAX_FORMATS);
        compositor.copy(copied(&names.map(|name| (name, b"".as_slice()))));
        assert_eq!(clipboard.read(LIMIT, soon()).unwrap(), []);
        // Only these exact names are special.
        let others: &[(&str, &[u8])] = &[("save_targets", b"a"), ("DELETED", b"b")];
        compositor.copy(copied(others));
        assert_eq!(clipboard.read(LIMIT, soon()).unwrap(), formats(others));
    }
}

/// The formats of a picture, with a size of one byte each. The number says when
/// it is read. Without one, it is not requested.
const PICTURE: &[(&str, Option<usize>)] = &[
    ("image/jpeg", Some(15)),
    ("image/bmp", Some(14)),
    ("image/x-xcf", Some(13)),
    ("application/x-qt-image", Some(12)),
    ("image/avif", None),
    ("image/tiff", None),
    ("image/x-example", None),
    ("application/ico", None),
    ("text/ico", None),
    ("image/svg+xml", Some(4)),
    ("image/svg+xml-compressed", Some(5)),
    ("image/x-inkscape-svg", Some(6)),
    ("image/gif", Some(7)),
    ("image/x-emf", Some(8)),
    ("image/x-wmf", Some(9)),
    ("image/emf", Some(10)),
    ("image/wmf", Some(11)),
    ("image/png", Some(3)),
    ("text/html", Some(0)),
    ("x-example/a", Some(1)),
    ("application/x-kolourpaint", Some(2)),
];

fn picture() -> Vec<(String, Vec<u8>)> {
    let names = PICTURE.iter().map(|(name, _)| name.to_string());
    names.map(|name| (name, b"1".into())).collect()
}

/// The names in `PICTURE` that are read among the first `count`.
fn first_read(count: usize) -> Vec<&'static str> {
    let names = PICTURE.iter().copied();
    let first = names.filter(|(_, turn)| turn.is_some_and(|turn| turn < count));
    first.map(|(name, _)| name).collect()
}

fn names(formats: &[Format]) -> Vec<&str> {
    let names = formats.iter().map(|format| format.mime_type.as_str());
    names.collect()
}

const ALL_READ: usize = 16;
const REQUIRED: usize = 12;

/// Enough to read a picture on a busy machine.
const AMPLE: Duration = Duration::from_millis(1500);

#[test]
fn beside_a_png_other_encodings_are_read_last_or_not_at_all() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(picture());
    let read = open(&compositor).read(LIMIT, soon()).unwrap();
    // What is kept has the offered order.
    assert_eq!(names(&read), first_read(ALL_READ));
    let mut in_turn = PICTURE.to_vec();
    in_turn.retain(|(_, turn)| turn.is_some());
    in_turn.sort_by_key(|(_, turn)| *turn);
    let in_turn: Vec<_> = in_turn.iter().map(|(name, _)| *name).collect();
    assert_eq!(compositor.received(), in_turn);
}

#[test]
fn beside_a_png_only_other_encodings_are_dropped_at_a_limit() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(picture());
    let mut clipboard = open(&compositor);
    for count in REQUIRED..=ALL_READ {
        let read = clipboard.read(count, soon()).unwrap();
        assert_eq!(names(&read), first_read(count));
    }
    assert!(clipboard.read(REQUIRED - 1, soon()).is_err());

    compositor.stick_owner_for("image/bmp");
    let started = Instant::now();
    let read = clipboard.read(LIMIT, started + AMPLE).unwrap();
    assert_eq!(names(&read), first_read(ALL_READ - 2));
    assert!(started.elapsed() <= AMPLE);
}

/// Dropping one of these would lose content.
#[test]
fn a_required_format_that_does_not_arrive_is_named() {
    std::thread::scope(|scope| {
        for name in first_read(REQUIRED) {
            scope.spawn(move || {
                let compositor = FakeCompositor::start(Protocols::Ext);
                compositor.copy(picture());
                compositor.stick_owner_for(name);
                let mut clipboard = open(&compositor);
                let error = clipboard.read(LIMIT, Instant::now() + AMPLE);
                let error = error.unwrap_err().to_string();
                assert!(error.ends_with(&format!(" {name}")), "{error}");
            });
        }
    });
}

#[test]
fn a_vector_image_beside_a_png_that_is_too_large_is_not_dropped() {
    let image = image();
    let fits = image.len();
    for (svg, png, too_large) in [
        (&b"<svg/>"[..], &image[..], "image/svg+xml"),
        (&image, b"png", "image/svg+xml"),
        (b"<svg/>", &[&image[..], b"1"].concat(), "image/png"),
    ] {
        let compositor = FakeCompositor::start(Protocols::Ext);
        compositor.copy(copied(&[("image/svg+xml", svg), ("image/png", png)]));
        let error = open(&compositor).read(fits, soon()).unwrap_err();
        assert!(error.to_string().ends_with(too_large), "{error}");
        assert!(format!("{error:#}").contains("size limit"), "{error:#}");
    }
}

/// LibreOffice's name for SVG.
const SVG_WITH_PARAMETER: &str = "image/svg+xml;windows_formatname=\"image/svg+xml\"";

#[tokio::test]
async fn a_vector_image_whose_name_has_parameters_is_kept_beside_a_png() {
    for protocols in EACH {
        for name in [
            SVG_WITH_PARAMETER,
            " Image/SVG+xml ; a=b;c",
            "image/gif;a=b",
        ] {
            let contents: &[(&str, &[u8])] = &[(name, b"drawing"), ("image/png", b"png")];
            let compositor = FakeCompositor::start(protocols);
            let more: &[(&str, &[u8])] = &[("image/avif", b"avif")];
            compositor.copy(copied(&[more, contents].concat()));
            let mut clipboard = open(&compositor);
            let read = clipboard.read(LIMIT, soon()).unwrap();
            assert_eq!(read, formats(contents));
            assert_eq!(compositor.received(), ["image/png", name]);

            let mut offer = clipboard.offer(read, None).unwrap();
            offer.wait_until_set(WAIT).await.unwrap();
            assert_eq!(compositor.mime_types(), [name, "image/png"]);
            assert_eq!(read_all(compositor.request(name)), b"drawing");
        }
    }
}

#[test]
fn a_vector_image_whose_name_has_parameters_is_named_if_it_does_not_arrive() {
    let contents: &[(&str, &[u8])] = &[(SVG_WITH_PARAMETER, b"drawing"), ("image/png", b"png")];
    for (stuck, max_bytes) in [(true, LIMIT), (false, 9)] {
        let compositor = FakeCompositor::start(Protocols::Ext);
        compositor.copy(copied(contents));
        if stuck {
            compositor.stick_owner_for(SVG_WITH_PARAMETER);
        }
        let error = open(&compositor).read(max_bytes, Instant::now() + AMPLE);
        let error = error.unwrap_err().to_string();
        assert!(
            error.ends_with(&format!(" {SVG_WITH_PARAMETER}")),
            "{error}"
        );
    }
}

#[test]
fn a_png_whose_name_has_parameters_makes_nothing_unnecessary() {
    let mut contents = picture();
    let png = contents.iter_mut().find(|(name, _)| name == "image/png");
    png.unwrap().0 = "image/png;x=y".into();
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(contents.clone());
    let mut clipboard = open(&compositor);
    let read = clipboard.read(contents.len(), soon()).unwrap();
    let read = read.into_iter();
    let read: Vec<_> = read
        .map(|format| (format.mime_type, format.bytes))
        .collect();
    assert_eq!(read, contents);
    assert!(clipboard.read(contents.len() - 1, soon()).is_err());
}

#[test]
fn without_a_png_that_holds_anything_every_format_is_required() {
    for with_empty_png in [false, true] {
        let mut contents = picture();
        let png = contents.iter().position(|(name, _)| name == "image/png");
        if with_empty_png {
            contents[png.unwrap()].1.clear();
        } else {
            contents.remove(png.unwrap());
        }
        let size = contents.iter().map(|(_, bytes)| bytes.len()).sum();
        let compositor = FakeCompositor::start(Protocols::Ext);
        compositor.copy(contents.clone());
        let mut clipboard = open(&compositor);
        let read = clipboard.read(size, soon()).unwrap();
        let read = read
            .into_iter()
            .map(|format| (format.mime_type, format.bytes));
        assert_eq!(read.collect::<Vec<_>>(), contents);
        assert!(clipboard.read(size - 1, soon()).is_err());
        compositor.stick_owner_for("image/avif");
        assert!(clipboard.read(LIMIT, Instant::now() + SHORT).is_err());
    }
}

/// GIMP does this.
#[test]
fn a_repeated_name_beside_a_png_is_read_once() {
    let contents: &[(&str, &[u8])] = &[("image/bmp", b"bitmap"), ("image/png", b"png")];
    let ico: (&str, &[u8]) = ("text/ico", b"icon");
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[contents, &[ico, ico], contents].concat()));
    let read = open(&compositor).read(9, soon()).unwrap();
    assert_eq!(read, formats(contents));
    assert_eq!(compositor.received(), ["image/png", "image/bmp"]);
}

#[test]
fn a_format_that_could_not_be_offered_again_is_not_read() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let long = "x".repeat(MAX_MIME_TYPE_BYTES + 1);
    compositor.copy(copied(&[("text/plain", b"a"), (&long, b"b")]));
    let error = open(&compositor).read(LIMIT, soon()).unwrap_err();
    assert!(format!("{error:#}").contains("MIME type"), "{error:#}");
}

#[test]
fn the_format_names_are_known_without_a_read() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let mut clipboard = open(&compositor);
        assert_eq!(clipboard.mime_types(soon()).unwrap(), [""; 0]);
        compositor.copy(copied(&[("text/plain", b"a"), ("x-example-mark", b"")]));
        let names = clipboard.mime_types(soon()).unwrap();
        assert_eq!(names, ["text/plain", "x-example-mark"]);
        assert_eq!(compositor.received(), [""; 0]);
    }
}

#[test]
fn a_change_after_a_read_is_noticed() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"a")]));
    let mut clipboard = open(&compositor);
    // Nothing has been read yet.
    assert!(clipboard.changed_since_read(soon()).unwrap());
    clipboard.read(LIMIT, soon()).unwrap();
    assert!(!clipboard.changed_since_read(soon()).unwrap());
    // The same contents, but a new copy.
    compositor.copy(copied(&[("text/plain", b"a")]));
    assert!(clipboard.changed_since_read(soon()).unwrap());
    clipboard.read(LIMIT, soon()).unwrap();
    compositor.clear();
    assert!(clipboard.changed_since_read(soon()).unwrap());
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
        let mut offer = open(&compositor).offer(formats(contents), None).unwrap();
        compositor.wait_for_mime_types(&["x-example-mark", "text/plain", "image/png"]);
        assert_eq!(offer.status().formats, vec![FormatUse::default(); 3]);

        assert_eq!(read_all(compositor.request("x-example-mark")), b"secret");
        let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
        let status = status.await.unwrap();
        let mark = &status.formats[0];
        assert_eq!((mark.requested, mark.failed), (1, 0));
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

/// The thread cannot see when a request arrived, only that it was not there at
/// the read before.
#[tokio::test]
async fn an_answer_says_after_which_time_it_was_asked_for() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let image = image();
    let contents: &[(&str, &[u8])] = &[("image/png", &image), ("text/plain", b"typed")];
    let mut offer = open(&compositor).offer(formats(contents), None).unwrap();
    compositor.wait_for_mime_types(&["image/png", "text/plain"]);
    // Each check makes the thread read the connection.
    assert!(offer.check_current(WAIT).await.unwrap());
    let checked = Instant::now();
    assert!(offer.check_current(WAIT).await.unwrap());
    let asked = Instant::now();
    let slow = compositor.request("image/png");
    std::thread::sleep(SHORT);
    let drained = Instant::now();
    assert_eq!(read_all(slow), image);
    let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
    let answer = status.await.unwrap().formats[0].slowest_answer.unwrap();
    assert!(checked - WAIT < answer.asked_after && answer.asked_after <= asked);
    assert!(drained <= answer.ended);
    assert!(answer.longest_wait() >= SHORT);
    // A quicker one later does not hide the slow one. On a busy machine it can be
    // the slower one.
    drop(read_all(compositor.request("image/png")));
    let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 2);
    let slowest = status.await.unwrap().formats[0].slowest_answer.unwrap();
    assert!(slowest.longest_wait() >= answer.longest_wait());
}

#[tokio::test]
async fn another_client_reads_an_offer_back() {
    let contents: &[(&str, &[u8])] = &[("text/plain", b"typed"), ("x-example-mark", b"secret")];
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let _offer = open(&compositor).offer(formats(contents), None).unwrap();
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
    let mut offer = open(&compositor).offer(formats(contents), None).unwrap();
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
    let offer = open(&compositor).offer(formats(&[("image/png", &image)]), None);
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

/// The reader is gone before the client learns of its request.
fn ask_and_leave(compositor: &FakeCompositor, mime_type: &str) {
    compositor.freeze();
    drop(compositor.request(mime_type));
    compositor.thaw();
}

#[tokio::test]
async fn an_empty_format_is_not_delivered_to_a_reader_that_left() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let offer = open(&compositor).offer(formats(&[("x-example-empty", b"")]), None);
    let mut offer = offer.unwrap();
    compositor.wait_for_mime_types(&["x-example-empty"]);
    ask_and_leave(&compositor, "x-example-empty");
    let status = offer.wait_until(WAIT, |status| {
        status.formats[0].delivered + status.formats[0].failed == 1
    });
    assert_eq!(status.await.unwrap().formats[0].failed, 1);
    assert_eq!(read_all(compositor.request("x-example-empty")), b"");
    let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
    status.await.unwrap();
}

/// Each read makes room, so this reader never counts as stalled.
#[tokio::test]
async fn a_trickling_reader_does_not_keep_an_ended_offer_alive() {
    let image = vec![7; 4_000_000];
    for replaced in [true, false] {
        let compositor = FakeCompositor::start(Protocols::Ext);
        let offer = open(&compositor).offer(formats(&[("image/png", &image)]), None);
        let mut offer = offer.unwrap();
        compositor.wait_for_mime_types(&["image/png"]);
        let mut slow = compositor.request("image/png");
        let status = offer.wait_until(WAIT, |status| status.formats[0].requested == 1);
        status.await.unwrap();
        if replaced {
            compositor.copy(copied(&[("text/plain", b"newer")]));
        } else {
            drop(offer);
        }
        let started = Instant::now();
        let mut left = image.len();
        loop {
            let count = slow.read(&mut [0; 8192]).unwrap();
            if count == 0 {
                break;
            }
            left -= count;
            assert!(started.elapsed() < LAST_READERS + WAIT);
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(left > 0);
    }
}

#[tokio::test]
async fn an_unknown_format_is_answered_with_nothing() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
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
        let offer = open(&compositor).offer(formats(&[("image/png", &image)]), None);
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
    let older = open(&compositor).offer(formats(&[("text/plain", b"older")]), None);
    let mut older = older.unwrap();
    assert!(older.check_current(WAIT).await.unwrap());
    let newer = open(&compositor).offer(formats(&[("text/plain", b"newer")]), None);
    let mut newer = newer.unwrap();
    assert!(newer.check_current(WAIT).await.unwrap());
    let status = older.wait_until(WAIT, |_| false).await.unwrap();
    assert_eq!(status.end, Some(OfferEnd::Replaced));
    drop(older);
    assert!(newer.check_current(WAIT).await.unwrap());
}

#[tokio::test]
async fn an_offer_says_what_it_replaced() {
    let typed = formats(&[("text/plain", b"typed")]);
    let newer = || copied(&[("text/plain", b"newer")]);
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        compositor.copy(copied(&[("text/plain", b"old")]));
        let mut offer = open(&compositor).offer(typed.clone(), None).unwrap();
        assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Known);

        // Between the last check and the offer.
        let mut clipboard = open(&compositor);
        clipboard.mime_types(soon()).unwrap();
        compositor.copy(newer());
        let mut offer = clipboard.offer(typed.clone(), None).unwrap();
        assert_eq!(
            offer.wait_until_set(WAIT).await.unwrap(),
            Replaced::NewerCopy
        );

        // What happens right after the offer does not hide that.
        for clear in [false, true] {
            let mut clipboard = open(&compositor);
            clipboard.mime_types(soon()).unwrap();
            compositor.copy(newer());
            if clear {
                compositor.clear_after_next_offer();
            } else {
                compositor.copy_after_next_offer(newer());
            }
            let mut offer = clipboard.offer(typed.clone(), None).unwrap();
            let replaced = offer.wait_until_set(WAIT).await.unwrap();
            assert_eq!(replaced, Replaced::NewerCopy, "{clear}");
        }

        // Copied after the offer, so nothing was lost.
        compositor.copy(newer());
        compositor.copy_after_next_offer(newer());
        let mut offer = open(&compositor).offer(typed.clone(), None).unwrap();
        assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Known);
        let status = offer.wait_until(WAIT, |_| false).await.unwrap();
        assert_eq!(status.end, Some(OfferEnd::Replaced));

        compositor.copy_after_next_offer(newer());
        compositor.copy_after_next_offer(newer());
        let mut offer = open(&compositor).offer(typed.clone(), None).unwrap();
        assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Known);

        // A clear after the offer was not overwritten.
        let clipboard = open(&compositor);
        compositor.clear_after_next_offer();
        let mut offer = clipboard.offer(typed.clone(), None).unwrap();
        assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Known);
        compositor.copy(newer());

        // A cleared clipboard holds nothing to lose.
        for copied_before in [false, true] {
            let clipboard = open(&compositor);
            if copied_before {
                compositor.copy(newer());
            }
            compositor.clear();
            let mut offer = clipboard.offer(typed.clone(), None).unwrap();
            assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Nothing);
        }
    }
}

#[tokio::test]
async fn a_copy_before_the_offer_is_set_does_not_pass_for_it() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        compositor.copy(copied(&[("text/plain", b"old")]));
        compositor.delay_next_offer(10 * SHORT);
        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
        let mut offer = offer.unwrap();
        compositor.wait_for_delayed_offer();
        compositor.copy(copied(&[("text/new", b"new")]));
        let replaced = offer.wait_until_set(WAIT).await.unwrap();
        assert_eq!(replaced, Replaced::NewerCopy);
        assert_eq!(compositor.mime_types(), ["text/plain"]);
    }
}

/// Only the first [`MAX_FORMATS`] names are kept. With that many in the offer,
/// those that are kept are exactly the offer's.
#[tokio::test]
async fn a_copy_with_one_more_name_does_not_pass_for_the_offer() {
    for count in [1, MAX_FORMATS] {
        let names = (0..=count).map(|n| format!("x-example/{n}"));
        let newer: Vec<_> = names.map(|name| (name, Vec::new())).collect();
        let own = newer[..count].iter().cloned();
        let own = own.map(|(mime_type, bytes)| Format { mime_type, bytes });
        let compositor = FakeCompositor::start(Protocols::Ext);
        compositor.copy(copied(&[("text/plain", b"old")]));
        compositor.delay_next_offer(10 * SHORT);
        let offer = open(&compositor).offer(own.collect::<Vec<_>>(), None);
        let mut offer = offer.unwrap();
        compositor.wait_for_delayed_offer();
        compositor.copy(newer);
        let replaced = offer.wait_until_set(WAIT).await.unwrap();
        assert_eq!(replaced, Replaced::NewerCopy, "{count}");
    }
}

#[tokio::test]
async fn an_offer_is_recognized_in_any_order_of_its_names() {
    let contents = formats(&[("text/html", b"<b>x</b>"), ("text/plain", b"x")]);
    for protocols in EACH {
        for clear in [false, true] {
            let compositor = FakeCompositor::start(protocols);
            compositor.reverse_names();
            compositor.copy(copied(&[("text/plain", b"old")]));
            if clear {
                compositor.clear_after_next_offer();
            }
            let mut offer = open(&compositor).offer(contents.clone(), None).unwrap();
            assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Known);
            if !clear {
                // A read keeps the order that the compositor gives.
                let mut other = open(&compositor);
                let names = other.mime_types(soon()).unwrap();
                assert_eq!(names, ["text/plain", "text/html"]);
                compositor.copy(copied(&[("text/plain", b"newer")]));
            }
            let status = offer.wait_until(WAIT, |_| false).await.unwrap();
            assert_eq!(status.end, Some(OfferEnd::Replaced));
        }
    }
}

/// The old owner writes half of the image, and the reader leaves before that.
#[test]
fn the_fake_compositor_survives_a_reader_that_leaves() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("image/png", &image())]));
    compositor.copy_during_next_read(copied(&[("text/plain", b"new")]));
    let read = open(&compositor).read(10, soon()).unwrap();
    assert_eq!(read, formats(&[("text/plain", b"new")]));
}

#[tokio::test]
async fn the_fake_compositor_does_not_set_an_offer_that_is_gone() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        compositor.delay_next_offer(3 * SHORT);
        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
        drop(offer.unwrap());
        std::thread::sleep(6 * SHORT);
        assert_eq!(compositor.mime_types(), [""; 0]);
        assert_eq!(compositor.copies(), 0);
    }
}

#[tokio::test]
async fn other_clients_see_that_an_offer_was_withdrawn() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let mut other = open(&compositor);
        let mut offer = open(&compositor)
            .offer(formats(&[("text/plain", b"typed")]), None)
            .unwrap();
        offer.wait_until_set(WAIT).await.unwrap();
        assert_eq!(other.mime_types(soon()).unwrap(), ["text/plain"]);
        drop(offer);
        compositor.wait_for_mime_types(&[]);
        assert_eq!(other.mime_types(soon()).unwrap(), [""; 0]);
        assert_eq!(compositor.withdrawals(), 1);
    }
}

/// KWin does this to a source with this format while the clipboard is not empty.
#[tokio::test]
async fn an_offer_that_the_compositor_refuses_is_never_set() {
    let contents = formats(&[("text/plain", b"old"), (ONLY_REPLACE_EMPTY, b"1")]);
    for protocols in EACH {
        for copied_meanwhile in [false, true] {
            let compositor = FakeCompositor::start(protocols);
            compositor.copy(copied(&[("text/plain", b"typed")]));
            let clipboard = open(&compositor);
            if copied_meanwhile {
                compositor.copy(copied(&[("text/plain", b"new")]));
                compositor.copy(copied(&[("text/plain", b"newer")]));
            }
            let mut offer = clipboard.offer(contents.clone(), None).unwrap();
            let error = offer.wait_until_set(WAIT).await.unwrap_err();
            assert!(error.to_string().contains("refused"), "{error:#}");
            assert_eq!(offer.status().end, Some(OfferEnd::Refused));
            assert_eq!(offer.status().replaced, None);
            assert!(!offer.check_current(WAIT).await.unwrap());
        }

        // Other copies right before and after do not make it look replaced.
        let compositor = FakeCompositor::start(protocols);
        compositor.copy(copied(&[("text/plain", b"typed")]));
        compositor.copy_before_next_offer(copied(&[("text/new", b"new")]));
        compositor.copy_after_next_offer(copied(&[("text/newer", b"newer")]));
        let mut offer = open(&compositor).offer(contents.clone(), None).unwrap();
        let error = offer.wait_until_set(WAIT).await.unwrap_err();
        assert!(error.to_string().contains("refused"), "{error:#}");

        // An empty clipboard takes it.
        let compositor = FakeCompositor::start(protocols);
        let mut offer = open(&compositor).offer(contents.clone(), None).unwrap();
        assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Nothing);
    }
}

/// The cancellation and the report of what comes next can arrive separately.
#[test]
fn an_offer_whose_replacement_is_not_reported_yet_was_set() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"typed")]));
    // The report of this copy stands for the report of the offer.
    let mut state = open(&compositor).state;
    state.taking = Some(Taking {
        before: 0,
        after: state.roundtrips_done,
        selections_before: 0,
        known_selections: 0,
        mime_types: vec!["text/plain".into()],
        result: None,
    });
    state.cancel();
    state.judge_offer();
    assert_eq!(state.replaced_by_offer(), Some(Replaced::Nothing));
    assert_eq!(state.offer_end(), Some(OfferEnd::Replaced));
}

#[tokio::test]
async fn an_offer_that_is_cleared_at_once_was_set() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.clear_after_next_offer();
    let mut offer = open(&compositor)
        .offer(formats(&[("text/plain", b"typed")]), None)
        .unwrap();
    assert_eq!(offer.wait_until_set(WAIT).await.unwrap(), Replaced::Nothing);
    let status = offer.wait_until(WAIT, |_| false).await.unwrap();
    assert_eq!(status.end, Some(OfferEnd::Replaced));
}

const MARK: &str = "x-example-mark";

fn guard(hold: bool) -> Option<Guard> {
    Some(Guard {
        mark: 0,
        limit: 4 * SHORT,
        hold,
    })
}

/// An offer with a mark and a text.
fn guarded(compositor: &FakeCompositor, hold: bool) -> ActiveOffer {
    let contents = formats(&[(MARK, b"secret"), ("text/plain", b"typed")]);
    let offer = open(compositor).offer(contents, guard(hold)).unwrap();
    compositor.wait_for_mime_types(&[MARK, "text/plain"]);
    offer
}

#[tokio::test]
async fn held_formats_wait_for_their_release() {
    for protocols in EACH {
        let compositor = FakeCompositor::start(protocols);
        let mut offer = guarded(&compositor, true);
        assert_eq!(offer.status().access, Access::Held);
        let early = compositor.request("text/plain");
        let left = compositor.request("text/plain");
        // The mark never waits, and its delivery alone releases nothing.
        assert_eq!(read_all(compositor.request(MARK)), b"secret");
        drop(left);
        let status = offer.wait_until(WAIT, |status| {
            status.formats[0].delivered == 1 && status.formats[1].failed == 1
        });
        assert_eq!(status.await.unwrap().formats[1].delivered, 0);
        // Longer than a reader may stall, but this one is waiting for us.
        std::thread::sleep(STALLED_READER + SHORT);
        assert_eq!(offer.status().formats[1].failed, 1);

        offer.release().unwrap();
        assert_eq!(read_all(early), b"typed");
        assert_eq!(read_all(compositor.request("text/plain")), b"typed");
        assert_eq!(offer.status().access, Access::Open);
    }
}

#[tokio::test]
async fn a_refused_offer_still_answers_the_mark() {
    for released in [false, true] {
        let compositor = FakeCompositor::start(Protocols::Ext);
        let mut offer = guarded(&compositor, true);
        if released {
            offer.release().unwrap();
        }
        offer.refuse().unwrap();
        let status = offer.wait_until(WAIT, |status| status.access == Access::Refused);
        status.await.unwrap();
        // Nothing brings the text back.
        offer.release().unwrap();
        assert_eq!(read_all(compositor.request("text/plain")), b"");
        assert_eq!(read_all(compositor.request(MARK)), b"secret");
        let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
        let status = status.await.unwrap();
        assert_eq!(status.access, Access::Refused);
        assert_eq!(status.formats[1].delivered, 0);
        assert!(offer.check_current(WAIT).await.unwrap());
    }
}

#[tokio::test]
async fn a_held_reader_gets_nothing_when_the_offer_is_refused_or_ends() {
    for case in ["refused", "replaced", "withdrawn"] {
        let compositor = FakeCompositor::start(Protocols::Ext);
        let mut offer = guarded(&compositor, true);
        let waiting = compositor.request("text/plain");
        let status = offer.wait_until(WAIT, |status| status.formats[1].requested == 1);
        status.await.unwrap();
        match case {
            "refused" => offer.refuse().unwrap(),
            "replaced" => compositor.copy(copied(&[("text/plain", b"newer")])),
            _ => drop(offer),
        }
        let started = Instant::now();
        assert_eq!(read_all(waiting), b"", "{case}");
        assert!(started.elapsed() < LAST_READERS, "{case}");
    }
}

/// The clipboard manager may have given up on the mark, and so may take the text
/// for an ordinary copy.
#[tokio::test]
async fn a_late_mark_ends_the_text_for_good() {
    let image = image();
    let contents: &[(&str, &[u8])] = &[
        (MARK, &image),
        ("text/plain", b"typed"),
        ("image/png", &image),
    ];
    for hold in [true, false] {
        let compositor = FakeCompositor::start(Protocols::Ext);
        let offer = open(&compositor).offer(formats(contents), guard(hold));
        let mut offer = offer.unwrap();
        compositor.wait_for_mime_types(&[MARK, "text/plain", "image/png"]);
        offer.release().unwrap();
        assert_eq!(read_all(compositor.request("text/plain")), b"typed");
        let started = compositor.request("image/png");
        let status = offer.wait_until(WAIT, |status| status.formats[2].requested == 1);
        status.await.unwrap();

        // This mark does not fit into the pipe, so the answer ends late. Its
        // reader is slow, but takes a little so often that it does not count as
        // stalled, even on a busy machine.
        let asked = Instant::now();
        let mut mark = compositor.request(MARK);
        let text = compositor.request("text/plain");
        let mut start = Vec::new();
        while asked.elapsed() < 6 * SHORT {
            std::thread::sleep(SHORT / 5);
            let mut page = [0; 4096];
            mark.read_exact(&mut page).unwrap();
            start.extend(page);
        }
        assert_eq!([start, read_all(mark)].concat(), image);
        assert_eq!(read_all(text), b"");
        assert!(read_all(started).len() < image.len());
        // A later mark in good time does not bring it back.
        assert_eq!(read_all(compositor.request(MARK)), image);
        offer.release().unwrap();
        assert_eq!(read_all(compositor.request("text/plain")), b"");
        let status = offer.status();
        assert_eq!(status.access, Access::Refused);
        assert_eq!(status.formats[1].delivered, 1);
    }
}

#[tokio::test]
async fn a_mark_that_was_not_taken_ends_the_text() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let mut offer = guarded(&compositor, false);
    ask_and_leave(&compositor, MARK);
    let status = offer.wait_until(WAIT, |status| status.access == Access::Refused);
    assert_eq!(status.await.unwrap().formats[0].failed, 1);
    assert_eq!(read_all(compositor.request("text/plain")), b"");
}

/// The thread counts from its previous read, so that must not be long ago just
/// because nobody asked for anything.
#[tokio::test]
async fn a_mark_that_is_asked_for_after_a_while_is_not_late() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let mut offer = guarded(&compositor, false);
    std::thread::sleep(10 * SHORT);
    assert_eq!(read_all(compositor.request(MARK)), b"secret");
    let status = offer.wait_until(WAIT, |status| status.formats[0].delivered == 1);
    assert_eq!(status.await.unwrap().access, Access::Open);
    assert_eq!(read_all(compositor.request("text/plain")), b"typed");
}

#[tokio::test]
async fn a_frozen_compositor_leaves_the_check_unanswered() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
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
        let offer = open(&compositor).offer(formats(&[("image/png", &image)]), None);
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
        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
        let mut offer = offer.unwrap();
        assert!(offer.check_current(WAIT).await.unwrap());
        compositor.finish_devices();
        let status = offer.wait_until(WAIT, |_| false).await.unwrap();
        assert!(matches!(status.end, Some(OfferEnd::Lost(_))), "{status:?}");

        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
        let mut offer = offer.unwrap();
        assert!(offer.check_current(WAIT).await.unwrap());
        drop(compositor);
        let status = offer.wait_until(WAIT, |_| false).await.unwrap();
        assert!(matches!(status.end, Some(OfferEnd::Lost(_))), "{status:?}");
        assert!(!offer.check_current(WAIT).await.unwrap());
    }
}

/// A check can meet the end of the offer at any point.
#[tokio::test]
async fn a_check_of_a_lost_offer_says_that_it_is_gone() {
    for _ in 0..50 {
        let compositor = FakeCompositor::start(Protocols::Ext);
        let offer = open(&compositor).offer(formats(&[("text/plain", b"typed")]), None);
        let mut offer = offer.unwrap();
        assert!(offer.check_current(WAIT).await.unwrap());
        compositor.finish_devices();
        while offer.check_current(WAIT).await.unwrap() {}
    }
}

#[test]
fn an_unusable_offer_is_refused_and_leaves_the_clipboard_alone() {
    let compositor = FakeCompositor::start(Protocols::Ext);
    compositor.copy(copied(&[("text/plain", b"old")]));
    let long = "x".repeat(MAX_MIME_TYPE_BYTES + 1);
    for mime_type in ["", "text\0plain", &long] {
        let clipboard = open(&compositor);
        assert!(clipboard
            .offer(formats(&[(mime_type, b"x")]), None)
            .is_err());
    }
    assert!(open(&compositor).offer(Vec::new(), None).is_err());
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
