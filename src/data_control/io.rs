//! Socket and pipe helpers.
//!
//! Adapted from `src/niri_clipboard.rs` in agent-sh/computer-use-linux v0.7.77:
//! `connect_wayland`, `nonblocking_pipe`, `wait_for_pipe`, and
//! `read_pipe_limited`. `poll` replaces that file's separate poll loops, and
//! the search for the socket is split from the connection.

use anyhow::{ensure, Context, Result};
use std::{
    ffi::OsString,
    fmt,
    fs::File,
    io::{self, Read},
    os::fd::{AsRawFd, OwnedFd},
    os::unix::net::UnixStream,
    path::PathBuf,
    time::Instant,
};

/// The compositor's socket, as the environment names it.
pub(crate) fn wayland_socket() -> Result<PathBuf> {
    socket_path(
        std::env::var_os("WAYLAND_DISPLAY"),
        std::env::var_os("XDG_RUNTIME_DIR"),
    )
}

pub(super) fn connect(deadline: Instant) -> Result<UnixStream> {
    let path = wayland_socket()?;
    let path = path.to_str().context("Wayland socket path is not UTF-8")?;
    crate::x11_display::connect_unix(path, deadline)
        .context("failed to connect to the Wayland compositor")
}

pub(super) fn socket_path(
    display: Option<OsString>,
    runtime_dir: Option<OsString>,
) -> Result<PathBuf> {
    let display = PathBuf::from(display.context("WAYLAND_DISPLAY is not set")?);
    if display.is_absolute() {
        return Ok(display);
    }
    let runtime_dir = PathBuf::from(
        runtime_dir.context("XDG_RUNTIME_DIR is not set; cannot locate the Wayland socket")?,
    );
    ensure!(
        runtime_dir.is_absolute(),
        "XDG_RUNTIME_DIR is not absolute; cannot locate the Wayland socket"
    );
    Ok(runtime_dir.join(display))
}

pub(super) fn poll_fd(fd: &impl AsRawFd, events: i16) -> libc::pollfd {
    libc::pollfd {
        fd: fd.as_raw_fd(),
        events,
        revents: 0,
    }
}

/// Wait until one of `fds` is ready or `deadline` passes. A signal can end the
/// wait early, so check `revents` and the time after it.
pub(super) fn poll(fds: &mut [libc::pollfd], deadline: Option<Instant>) -> io::Result<()> {
    let millis = match deadline {
        // Round up, so that the last wait does not spin.
        Some(deadline) => deadline
            .saturating_duration_since(Instant::now())
            .as_micros()
            .div_ceil(1000)
            .min(i32::MAX as u128) as i32,
        None => -1,
    };
    // SAFETY: fds is a live slice of initialized entries for the whole call.
    let ready = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, millis) };
    if ready < 0 {
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::Interrupted {
            return Err(error);
        }
        // poll leaves revents unset when it fails.
        fds.iter_mut().for_each(|fd| fd.revents = 0);
    }
    Ok(())
}

pub(super) fn nonblocking(fd: OwnedFd) -> io::Result<File> {
    let raw = fd.as_raw_fd();
    // SAFETY: fd owns the live descriptor for both fcntl calls.
    unsafe {
        let flags = libc::fcntl(raw, libc::F_GETFL);
        if flags < 0 || libc::fcntl(raw, libc::F_SETFL, flags | libc::O_NONBLOCK) < 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(File::from(fd))
}

/// Whether nobody holds the reading end of a pipe any more.
pub(super) fn reader_is_gone(writer: &File) -> io::Result<bool> {
    let mut fds = [poll_fd(writer, 0)];
    poll(&mut fds, Some(Instant::now()))?;
    Ok(fds[0].revents & libc::POLLERR != 0)
}

pub(super) fn should_retry(error: &io::Error) -> bool {
    matches!(
        error.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
    )
}

/// The contents are too large or too slow, but nothing failed.
#[derive(Debug)]
pub(super) enum LimitHit {
    Size,
    Time,
}

impl fmt::Display for LimitHit {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::Size => "the clipboard contents exceed the size limit",
            Self::Time => "the contents did not arrive in time",
        })
    }
}

impl std::error::Error for LimitHit {}

/// Read until the writer closes the pipe. Fails with [`LimitHit`] at a limit.
pub(super) fn read_to_end(fd: OwnedFd, limit: usize, deadline: Instant) -> Result<Vec<u8>> {
    let mut file = nonblocking(fd)?;
    let mut out = Vec::new();
    let mut buffer = [0u8; 64 * 1024];
    loop {
        match file.read(&mut buffer) {
            Ok(0) => return Ok(out),
            Ok(count) => {
                ensure!(count <= limit - out.len(), LimitHit::Size);
                out.extend_from_slice(&buffer[..count]);
            }
            Err(error) if should_retry(&error) => {
                poll(&mut [poll_fd(&file, libc::POLLIN)], Some(deadline))?;
            }
            Err(error) => return Err(error.into()),
        }
        ensure!(Instant::now() < deadline, LimitHit::Time);
    }
}
