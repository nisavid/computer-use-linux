use anyhow::{anyhow, Context, Result};
use std::{
    collections::BTreeSet,
    future::Future,
    io::{self, Read},
    os::{fd::AsRawFd, unix::process::CommandExt as _},
    process::{Command as StdCommand, ExitStatus, Output, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
    task::Poll,
    thread,
    time::Instant as StdInstant,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    sync::oneshot,
    task::JoinHandle,
    time::{Duration, Instant},
};

const COMMAND_TIMEOUT: Duration = Duration::from_secs(2);
pub(crate) const REAP_TIMEOUT: Duration = Duration::from_secs(1);
const MAX_COMMAND_OUTPUT_BYTES: usize = 8 * 1024 * 1024;
const BLOCKING_POLL_INTERVAL: Duration = Duration::from_millis(10);
const MAX_BLOCKING_DRAIN_BYTES: usize = 64 * 1024;
/// `exec` fails with ETXTBSY while any process holds a write handle on the
/// program file. That happens when a helper binary is being replaced, and in
/// tests when another thread forks while a fake script is still open for
/// writing: the child inherits the O_CLOEXEC handle until its own exec. The
/// window is short, so retry a few times with a growing pause (75 ms total).
const TEXT_FILE_BUSY_RETRIES: u32 = 5;
const TEXT_FILE_BUSY_BACKOFF: Duration = Duration::from_millis(5);

fn is_text_file_busy(error: &io::Error) -> bool {
    error.raw_os_error() == Some(libc::ETXTBSY)
}

/// `StdCommand::spawn` that retries a transient ETXTBSY.
pub(crate) fn spawn_std_retrying_busy(command: &mut StdCommand) -> io::Result<std::process::Child> {
    let mut attempt = 0;
    loop {
        match command.spawn() {
            Err(error) if is_text_file_busy(&error) && attempt < TEXT_FILE_BUSY_RETRIES => {
                attempt += 1;
                thread::sleep(TEXT_FILE_BUSY_BACKOFF * attempt);
            }
            result => return result,
        }
    }
}

async fn spawn_retrying_busy_checked(
    command: &mut Command,
    check_spawn: impl Fn() -> io::Result<()>,
) -> io::Result<Child> {
    let mut attempt = 0;
    loop {
        check_spawn()?;
        match command.spawn() {
            Err(error) if is_text_file_busy(&error) && attempt < TEXT_FILE_BUSY_RETRIES => {
                attempt += 1;
                tokio::time::sleep(TEXT_FILE_BUSY_BACKOFF * attempt).await;
            }
            result => return result,
        }
    }
}

pub(crate) async fn output(command: Command, action: &str) -> Result<Output> {
    output_with_timeout(command, action, COMMAND_TIMEOUT).await
}

pub(crate) async fn output_with_timeout(
    command: Command,
    action: &str,
    timeout: Duration,
) -> Result<Output> {
    run_command(
        command,
        action,
        timeout,
        None,
        || Ok(()),
        std::future::pending(),
    )
    .await
    .map_err(|error| match error {
        CommandError::NotStarted(error) => {
            anyhow::Error::new(error).context(format!("failed to {action}"))
        }
        CommandError::Unfinished(error) => error,
    })
}

#[derive(Debug)]
pub(crate) enum CommandError {
    /// The program never ran.
    NotStarted(io::Error),
    /// The program started but did not finish by itself, or its output was
    /// lost. Its process group has been killed.
    Unfinished(anyhow::Error),
}

/// Run a program that `check_spawn` can refuse before each spawn attempt, and
/// that is killed with its process group when `stop` completes. The timeout
/// counts from here, so retries of a busy spawn use it up too.
pub(crate) async fn run_command(
    mut command: Command,
    action: &str,
    timeout: Duration,
    input: Option<Vec<u8>>,
    check_spawn: impl Fn() -> io::Result<()>,
    stop: impl Future<Output = ()>,
) -> Result<Output, CommandError> {
    let deadline = Instant::now() + timeout;
    command
        .kill_on_drop(true)
        .process_group(0)
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let child = spawn_retrying_busy_checked(&mut command, check_spawn)
        .await
        .map_err(CommandError::NotStarted)?;
    supervise_child(child, action, deadline, timeout, input, stop)
        .await
        .map_err(CommandError::Unfinished)
}

pub(crate) fn output_blocking(command: &mut StdCommand, action: &str) -> Result<Output> {
    output_blocking_with_timeout(command, action, COMMAND_TIMEOUT)
}

pub(crate) fn output_blocking_with_timeout(
    command: &mut StdCommand,
    action: &str,
    timeout: Duration,
) -> Result<Output> {
    command
        .process_group(0)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child =
        spawn_std_retrying_busy(command).with_context(|| format!("failed to {action}"))?;
    let pgid = i32::try_from(child.id()).context("child process id did not fit in i32")?;
    let mut process_group = ProcessGroupGuard::new(pgid);
    let mut stdout = child
        .stdout
        .take()
        .context("command stdout was not piped")?;
    let mut stderr = child
        .stderr
        .take()
        .context("command stderr was not piped")?;
    if let Err(error) =
        set_nonblocking(stdout.as_raw_fd()).and_then(|()| set_nonblocking(stderr.as_raw_fd()))
    {
        terminate_blocking_process(&mut child, &mut process_group);
        return Err(error).with_context(|| format!("failed to configure {action} output pipes"));
    }

    let deadline = StdInstant::now() + timeout;
    let mut stdout_bytes = Vec::new();
    let mut stderr_bytes = Vec::new();
    let mut stdout_eof = false;
    let mut stderr_eof = false;
    loop {
        let previous_bytes = stdout_bytes.len() + stderr_bytes.len();
        if !stdout_eof {
            match drain_nonblocking(&mut stdout, &mut stdout_bytes) {
                Ok(eof) => stdout_eof = eof,
                Err(error) => {
                    terminate_blocking_process(&mut child, &mut process_group);
                    return Err(error)
                        .with_context(|| format!("failed to collect {action} stdout"));
                }
            }
        }
        if !stderr_eof {
            match drain_nonblocking(&mut stderr, &mut stderr_bytes) {
                Ok(eof) => stderr_eof = eof,
                Err(error) => {
                    terminate_blocking_process(&mut child, &mut process_group);
                    return Err(error)
                        .with_context(|| format!("failed to collect {action} stderr"));
                }
            }
        }
        if stdout_eof && stderr_eof {
            match process_group.reap(|| child.try_wait()) {
                Ok(Some(status)) => {
                    return Ok(Output {
                        status,
                        stdout: stdout_bytes,
                        stderr: stderr_bytes,
                    });
                }
                Ok(None) => {}
                Err(error) => {
                    terminate_blocking_process(&mut child, &mut process_group);
                    return Err(error).with_context(|| format!("failed to wait for {action}"));
                }
            }
        }
        if StdInstant::now() >= deadline {
            terminate_blocking_process(&mut child, &mut process_group);
            return Err(timeout_error(action, timeout));
        }
        // Wait for pipe activity instead of sleeping through newly available
        // output. Keep the wait bounded so child exit and deadline are checked.
        if stdout_bytes.len() + stderr_bytes.len() == previous_bytes {
            let mut pipes = [
                libc::pollfd {
                    fd: if stdout_eof { -1 } else { stdout.as_raw_fd() },
                    events: libc::POLLIN,
                    revents: 0,
                },
                libc::pollfd {
                    fd: if stderr_eof { -1 } else { stderr.as_raw_fd() },
                    events: libc::POLLIN,
                    revents: 0,
                },
            ];
            let wait = deadline
                .saturating_duration_since(StdInstant::now())
                .min(BLOCKING_POLL_INTERVAL);
            let wait_ms = i32::try_from(wait.as_millis()).unwrap_or(i32::MAX);
            let result =
                unsafe { libc::poll(pipes.as_mut_ptr(), pipes.len() as libc::nfds_t, wait_ms) };
            if result < 0 {
                let error = io::Error::last_os_error();
                if error.kind() != io::ErrorKind::Interrupted {
                    terminate_blocking_process(&mut child, &mut process_group);
                    return Err(error)
                        .with_context(|| format!("failed to wait for {action} output"));
                }
            }
        }
    }
}

async fn supervise_child(
    mut child: Child,
    action: &str,
    deadline: Instant,
    timeout: Duration,
    input: Option<Vec<u8>>,
    stop: impl Future<Output = ()>,
) -> Result<Output> {
    let pid = child
        .id()
        .and_then(|pid| i32::try_from(pid).ok())
        .context("spawned command did not have a usable process id")?;
    let mut process_group = ProcessGroupGuard::new(pid);
    let stdout = child
        .stdout
        .take()
        .context("command stdout was not piped")?;
    let stderr = child
        .stderr
        .take()
        .context("command stderr was not piped")?;
    let stdout_reader = tokio::spawn(read_pipe(stdout));
    let stderr_reader = tokio::spawn(read_pipe(stderr));
    let stdin_writer = match input {
        Some(input) => {
            let mut stdin = child.stdin.take().context("command stdin was not piped")?;
            Some(tokio::spawn(async move { stdin.write_all(&input).await }))
        }
        None => None,
    };

    let (cancel_tx, cancel_rx) = oneshot::channel();
    let (result_tx, mut result_rx) = oneshot::channel();
    let action = action.to_string();
    tokio::spawn(async move {
        supervise_command(
            child,
            &mut process_group,
            stdout_reader,
            stderr_reader,
            stdin_writer,
            cancel_rx,
            deadline,
            timeout,
            &action,
            result_tx,
        )
        .await;
    });

    let mut cancellation = CancelOnDrop(Some(cancel_tx));
    let result = tokio::select! {
        biased;
        result = &mut result_rx => {
            cancellation.0 = None;
            result
        }
        () = stop => {
            drop(cancellation);
            // The supervisor kills and reaps the program before it answers.
            result_rx.await
        }
    };
    result.context("command supervisor stopped before returning a result")?
}

#[allow(clippy::too_many_arguments)]
async fn supervise_command(
    mut child: Child,
    process_group: &mut ProcessGroupGuard,
    mut stdout_reader: JoinHandle<std::io::Result<Vec<u8>>>,
    mut stderr_reader: JoinHandle<std::io::Result<Vec<u8>>>,
    mut stdin_writer: Option<JoinHandle<std::io::Result<()>>>,
    mut cancel_rx: oneshot::Receiver<()>,
    deadline: Instant,
    timeout: Duration,
    action: &str,
    result_tx: oneshot::Sender<Result<Output>>,
) {
    enum Completion {
        Finished(Result<Output>),
        Timeout,
        Cancelled,
    }

    let completion = {
        // Keep the leader waitable until every inherited output descriptor is
        // closed, so its process-group id cannot be reused during cleanup.
        let command_completion = async {
            let stdin = async {
                match stdin_writer.as_mut() {
                    Some(writer) => writer
                        .await
                        .context("command stdin writer task failed")?
                        .context("failed to write command stdin"),
                    None => Ok(()),
                }
            };
            let stdout = async {
                (&mut stdout_reader)
                    .await
                    .context("command stdout reader task failed")?
                    .context("failed to read command stdout")
            };
            let stderr = async {
                (&mut stderr_reader)
                    .await
                    .context("command stderr reader task failed")?
                    .context("failed to read command stderr")
            };
            let ((), stdout, stderr) = tokio::try_join!(stdin, stdout, stderr)?;
            let mut wait = std::pin::pin!(child.wait());
            let status = std::future::poll_fn(|context| {
                let poll = || match wait.as_mut().poll(context) {
                    Poll::Ready(status) => status.map(Some),
                    Poll::Pending => Ok(None),
                };
                process_group
                    .reap(poll)
                    .transpose()
                    .map_or(Poll::Pending, Poll::Ready)
            })
            .await
            .context("failed to wait for command")?;
            Ok(Output {
                status,
                stdout,
                stderr,
            })
        };
        tokio::pin!(command_completion);
        tokio::select! {
            result = &mut command_completion => Completion::Finished(result),
            _ = tokio::time::sleep_until(deadline) => Completion::Timeout,
            _ = &mut cancel_rx => Completion::Cancelled,
        }
    };

    let result = match completion {
        Completion::Finished(Ok(output)) => Ok(output),
        Completion::Finished(Err(error)) => {
            terminate_command(
                &mut child,
                process_group,
                &mut stdout_reader,
                &mut stderr_reader,
                stdin_writer.as_mut(),
            )
            .await;
            Err(error).with_context(|| format!("failed to {action}"))
        }
        Completion::Timeout => {
            terminate_command(
                &mut child,
                process_group,
                &mut stdout_reader,
                &mut stderr_reader,
                stdin_writer.as_mut(),
            )
            .await;
            Err(timeout_error(action, timeout))
        }
        Completion::Cancelled => {
            terminate_command(
                &mut child,
                process_group,
                &mut stdout_reader,
                &mut stderr_reader,
                stdin_writer.as_mut(),
            )
            .await;
            Err(anyhow!("cancelled while trying to {action}"))
        }
    };
    let _ = result_tx.send(result);
}

async fn read_pipe(mut pipe: impl AsyncRead + Unpin) -> std::io::Result<Vec<u8>> {
    let mut output = Vec::new();
    let mut buffer = [0_u8; 8192];
    loop {
        let length = pipe.read(&mut buffer).await?;
        if length == 0 {
            break;
        }
        if output.len().saturating_add(length) > MAX_COMMAND_OUTPUT_BYTES {
            return Err(std::io::Error::other(format!(
                "command output exceeded {MAX_COMMAND_OUTPUT_BYTES} bytes"
            )));
        }
        output.extend_from_slice(&buffer[..length]);
    }
    Ok(output)
}

fn set_nonblocking(fd: std::os::fd::RawFd) -> io::Result<()> {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 {
        return Err(io::Error::last_os_error());
    }
    if unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn drain_nonblocking(reader: &mut impl Read, output: &mut Vec<u8>) -> io::Result<bool> {
    let mut buffer = [0_u8; 8192];
    let mut drained = 0;
    loop {
        match reader.read(&mut buffer) {
            Ok(0) => return Ok(true),
            Ok(length) => {
                if output.len().saturating_add(length) > MAX_COMMAND_OUTPUT_BYTES {
                    return Err(io::Error::other(format!(
                        "command output exceeded {MAX_COMMAND_OUTPUT_BYTES} bytes"
                    )));
                }
                output.extend_from_slice(&buffer[..length]);
                drained += length;
                if drained >= MAX_BLOCKING_DRAIN_BYTES {
                    return Ok(false);
                }
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => return Ok(false),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
}

fn terminate_blocking_process(
    child: &mut std::process::Child,
    process_group: &mut ProcessGroupGuard,
) {
    process_group.kill();
    process_group.disarm();
    let _ = child.kill();
    let deadline = StdInstant::now() + REAP_TIMEOUT;
    loop {
        match child.try_wait() {
            Ok(Some(_)) | Err(_) => return,
            Ok(None) if StdInstant::now() < deadline => thread::sleep(BLOCKING_POLL_INTERVAL),
            Ok(None) => return,
        }
    }
}

async fn terminate_command(
    child: &mut Child,
    process_group: &mut ProcessGroupGuard,
    stdout_reader: &mut JoinHandle<std::io::Result<Vec<u8>>>,
    stderr_reader: &mut JoinHandle<std::io::Result<Vec<u8>>>,
    stdin_writer: Option<&mut JoinHandle<std::io::Result<()>>>,
) {
    // Retire the group before its leader is reaped.
    process_group.kill();
    process_group.disarm();
    let _ = child.start_kill();
    let _ = tokio::time::timeout(REAP_TIMEOUT, child.wait()).await;
    stdout_reader.abort();
    stderr_reader.abort();
    if let Some(stdin_writer) = stdin_writer {
        stdin_writer.abort();
    }
}

fn timeout_error(action: &str, timeout: Duration) -> anyhow::Error {
    anyhow!(
        "timed out after {} ms while trying to {action}",
        timeout.as_millis()
    )
}

/// The process groups of this process's running helpers. An exit that skips
/// destructors has to kill them itself. Each entry's leader is still unreaped, so
/// its id names no other group.
static LIVE_PROCESS_GROUPS: Mutex<BTreeSet<i32>> = Mutex::new(BTreeSet::new());
/// Set when the process is about to exit: a helper that starts now is killed.
static EXITING: AtomicBool = AtomicBool::new(false);

/// Kill every helper of this module, with its descendants. A blocking caller could
/// otherwise start its next one, so that is killed too.
pub(crate) fn stop_helpers() {
    EXITING.store(true, Ordering::SeqCst);
    for pgid in LIVE_PROCESS_GROUPS.lock().unwrap().iter() {
        unsafe {
            libc::kill(-pgid, libc::SIGKILL);
        }
    }
}

struct ProcessGroupGuard {
    pgid: i32,
    armed: bool,
}

impl ProcessGroupGuard {
    fn new(pgid: i32) -> Self {
        LIVE_PROCESS_GROUPS.lock().unwrap().insert(pgid);
        let group = Self { pgid, armed: true };
        if EXITING.load(Ordering::SeqCst) {
            group.kill();
        }
        group
    }

    fn kill(&self) {
        if self.armed {
            unsafe {
                libc::kill(-self.pgid, libc::SIGKILL);
            }
        }
    }

    /// Run `wait`, which reaps the leader if it returns a status. The entry goes
    /// in the same step, because the id can be reused from then on.
    fn reap(
        &mut self,
        wait: impl FnOnce() -> io::Result<Option<ExitStatus>>,
    ) -> io::Result<Option<ExitStatus>> {
        let mut groups = LIVE_PROCESS_GROUPS.lock().unwrap();
        let status = wait()?;
        if status.is_some() {
            self.armed = false;
            groups.remove(&self.pgid);
        }
        Ok(status)
    }

    fn disarm(&mut self) {
        if std::mem::take(&mut self.armed) {
            LIVE_PROCESS_GROUPS.lock().unwrap().remove(&self.pgid);
        }
    }
}

impl Drop for ProcessGroupGuard {
    fn drop(&mut self) {
        self.kill();
        self.disarm();
    }
}

struct CancelOnDrop(Option<oneshot::Sender<()>>);

impl Drop for CancelOnDrop {
    fn drop(&mut self) {
        if let Some(cancel) = self.0.take() {
            let _ = cancel.send(());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, path::PathBuf, time::Instant};

    /// A script whose own write handle is still open: `exec` must fail with
    /// ETXTBSY until the handle closes.
    fn busy_script(label: &str) -> (PathBuf, std::fs::File) {
        busy_script_with_contents(label, b"#!/bin/sh\nexit 0\n")
    }

    fn busy_script_with_contents(label: &str, contents: &[u8]) -> (PathBuf, std::fs::File) {
        use std::io::Write as _;
        use std::os::unix::fs::PermissionsExt as _;
        let path = std::env::temp_dir().join(format!(
            "computer-use-linux-busy-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let mut file = std::fs::File::create(&path).unwrap();
        file.write_all(contents).unwrap();
        file.flush().unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700)).unwrap();
        (path, file)
    }

    #[test]
    fn blocking_spawn_waits_out_a_transient_text_file_busy() {
        let (path, writer) = busy_script("std");
        let direct = StdCommand::new(&path).spawn();
        assert!(
            direct.as_ref().err().is_some_and(is_text_file_busy),
            "an open write handle must make exec fail with ETXTBSY: {direct:?}"
        );
        let release = thread::spawn(move || {
            thread::sleep(Duration::from_millis(20));
            drop(writer);
        });

        let mut child = spawn_std_retrying_busy(&mut StdCommand::new(&path))
            .expect("retry must outlast a 20 ms busy window");
        assert!(child.wait().unwrap().success());
        release.join().unwrap();
        let _ = fs::remove_file(path);
    }

    #[tokio::test]
    async fn async_spawn_waits_out_a_transient_text_file_busy() {
        let (path, writer) = busy_script("tokio");
        let release = thread::spawn(move || {
            thread::sleep(Duration::from_millis(20));
            drop(writer);
        });

        let mut child = spawn_retrying_busy_checked(&mut Command::new(&path), || Ok(()))
            .await
            .expect("retry must outlast a 20 ms busy window");
        assert!(child.wait().await.unwrap().success());
        release.join().unwrap();
        let _ = fs::remove_file(path);
    }

    #[test]
    fn persistent_text_file_busy_is_still_reported() {
        let (path, writer) = busy_script("persistent");
        let started = Instant::now();

        let error = spawn_std_retrying_busy(&mut StdCommand::new(&path)).unwrap_err();

        assert!(is_text_file_busy(&error));
        assert!(
            started.elapsed() < Duration::from_millis(500),
            "the retry budget must stay short"
        );
        drop(writer);
        let _ = fs::remove_file(path);
    }

    #[tokio::test]
    async fn the_time_before_a_spawn_counts_against_the_timeout() {
        let mut command = Command::new("sh");
        command.args(["-c", "sleep 0.5"]);
        let limit = Duration::from_millis(900);
        let result = run_command(
            command,
            "run a late child",
            limit,
            None,
            || {
                // Stands in for the pauses between busy-file retries.
                thread::sleep(limit);
                Ok(())
            },
            std::future::pending(),
        )
        .await;
        let Err(CommandError::Unfinished(error)) = result else {
            panic!("the late child ran past the limit: {result:?}");
        };
        assert!(error.to_string().contains("timed out after 900 ms"));
    }

    fn is_zombie(pid: i32) -> bool {
        fs::read_to_string(format!("/proc/{pid}/stat"))
            .is_ok_and(|stat| stat.rsplit(')').next().unwrap().starts_with(" Z"))
    }

    /// `stop_helpers` holds the registry while it signals. A leader that exits
    /// then must stay unreaped, so that its id cannot name another group yet.
    #[test]
    fn a_sweep_never_sees_the_id_of_a_reaped_leader() {
        fn run_blocking(script: String) -> Result<Output> {
            let limit = Duration::from_secs(10);
            output_blocking_with_timeout(
                StdCommand::new("sh").args(["-c", &script]),
                "run a leader",
                limit,
            )
        }
        fn run_async(script: String) -> Result<Output> {
            let mut command = Command::new("sh");
            command.args(["-c", &script]);
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(output_with_timeout(
                    command,
                    "run a leader",
                    Duration::from_secs(10),
                ))
        }
        for (label, run) in [
            ("blocking", run_blocking as fn(String) -> Result<Output>),
            ("async", run_async),
        ] {
            let pid_path = temporary_pid_path(&format!("sweep-{label}"));
            let go_path = pid_path.with_extension("go");
            let script = format!(
                "printf %s $$ > '{}'; until [ -e '{}' ]; do sleep 0.01; done",
                pid_path.display(),
                go_path.display()
            );
            let helper = thread::spawn(move || run(script));
            let until = |ready: &dyn Fn() -> bool| {
                let started = Instant::now();
                while !ready() && started.elapsed() < Duration::from_secs(5) {
                    thread::sleep(Duration::from_millis(5));
                }
                ready()
            };
            let pid = || fs::read_to_string(&pid_path).ok()?.parse::<i32>().ok();
            assert!(
                until(&|| pid().is_some()),
                "{label}: the leader did not start"
            );
            let pid = pid().unwrap();
            assert!(until(&|| LIVE_PROCESS_GROUPS
                .lock()
                .unwrap()
                .contains(&pid)));

            let sweep = LIVE_PROCESS_GROUPS.lock().unwrap();
            fs::write(&go_path, "").unwrap();
            let exited = until(&|| is_zombie(pid));
            thread::sleep(Duration::from_millis(100));
            let kept = is_zombie(pid) && sweep.contains(&pid);
            drop(sweep);

            assert!(helper.join().unwrap().unwrap().status.success());
            assert!(
                exited && kept,
                "{label}: the leader was reaped during a sweep"
            );
            assert!(!LIVE_PROCESS_GROUPS.lock().unwrap().contains(&pid));
            let _ = fs::remove_file(pid_path);
            let _ = fs::remove_file(go_path);
        }
    }

    #[tokio::test]
    async fn timeout_kills_the_child_process() {
        let pid_path = temporary_pid_path("leader");
        let mut command = Command::new("sh");
        command.args([
            "-c",
            &format!("printf %s $$ > '{}'; exec sleep 60", pid_path.display()),
        ]);
        let started = Instant::now();

        let error = output_with_timeout(command, "run test child", Duration::from_millis(20))
            .await
            .unwrap_err();

        assert!(error.to_string().contains("timed out"));
        assert!(started.elapsed() < Duration::from_millis(500));
        let pid = wait_for_pid(&pid_path).await;
        wait_for_process_exit(pid).await;
        let _ = fs::remove_file(pid_path);
    }

    #[tokio::test]
    async fn timeout_kills_descendants_that_hold_output_pipes() {
        let leader_path = temporary_pid_path("group-leader");
        let descendant_path = temporary_pid_path("group-descendant");
        let mut command = Command::new("sh");
        command.args([
            "-c",
            &format!(
                "printf %s $$ > '{}'; sleep 60 & printf %s $! > '{}'; wait",
                leader_path.display(),
                descendant_path.display()
            ),
        ]);

        let error = output_with_timeout(command, "run process tree", Duration::from_millis(100))
            .await
            .unwrap_err();

        assert!(error.to_string().contains("timed out"));
        let leader = wait_for_pid(&leader_path).await;
        let descendant = wait_for_pid(&descendant_path).await;
        wait_for_process_exit(leader).await;
        wait_for_process_exit(descendant).await;
        let _ = fs::remove_file(leader_path);
        let _ = fs::remove_file(descendant_path);
    }

    #[tokio::test]
    async fn caller_cancellation_kills_the_process_group() {
        let leader_path = temporary_pid_path("cancel-leader");
        let descendant_path = temporary_pid_path("cancel-descendant");
        let mut command = Command::new("sh");
        command.args([
            "-c",
            &format!(
                "printf %s $$ > '{}'; sleep 60 & printf %s $! > '{}'; wait",
                leader_path.display(),
                descendant_path.display()
            ),
        ]);
        let task = tokio::spawn(output_with_timeout(
            command,
            "run cancellable process tree",
            Duration::from_secs(60),
        ));
        let leader = wait_for_pid(&leader_path).await;
        let descendant = wait_for_pid(&descendant_path).await;

        task.abort();
        let _ = task.await;

        wait_for_process_exit(leader).await;
        wait_for_process_exit(descendant).await;
        let _ = fs::remove_file(leader_path);
        let _ = fs::remove_file(descendant_path);
    }

    #[tokio::test]
    async fn cancellation_after_leader_exit_kills_pipe_holding_descendant() {
        let descendant_path = temporary_pid_path("post-exit-descendant");
        let mut command = Command::new("sh");
        command.args([
            "-c",
            &format!(
                "sleep 60 & printf %s $! > '{}'; exit 0",
                descendant_path.display()
            ),
        ]);
        let task = tokio::spawn(output_with_timeout(
            command,
            "collect descendant output",
            Duration::from_secs(60),
        ));
        let descendant = wait_for_pid(&descendant_path).await;
        tokio::time::sleep(Duration::from_millis(20)).await;
        assert!(
            !task.is_finished(),
            "descendant should still hold output pipes"
        );

        task.abort();
        let _ = task.await;

        wait_for_process_exit(descendant).await;
        let _ = fs::remove_file(descendant_path);
    }

    #[tokio::test]
    async fn output_with_stdin_writes_and_closes_input() {
        let mut command = Command::new("sh");
        command.args(["-c", "cat"]);

        let output = run_command(
            command,
            "echo stdin",
            Duration::from_secs(1),
            Some(b"portal input".to_vec()),
            || Ok(()),
            std::future::pending(),
        )
        .await
        .expect("stdin command should complete");

        assert!(output.status.success());
        assert_eq!(output.stdout, b"portal input");
    }

    #[tokio::test(flavor = "current_thread")]
    async fn busy_stdin_spawn_checks_cancellation_before_retry() {
        use std::cell::Cell;

        for cancel_on_backoff in [true, false] {
            let (path, writer) = busy_script_with_contents(
                "stdin-retry",
                b"#!/bin/sh\nprintf ran > \"$1\"\nexec cat\n",
            );
            let marker = path.with_extension("ran");
            let first_error = StdCommand::new(&path).arg(&marker).spawn().unwrap_err();
            assert!(is_text_file_busy(&first_error));

            let checks = Cell::new(0);
            let cancelled = Cell::new(false);
            let mut command = Command::new(&path);
            command.arg(&marker);
            let running = run_command(
                command,
                "run fixture command",
                Duration::from_secs(1),
                Some(b"fixture stdin".to_vec()),
                || {
                    checks.set(checks.get() + 1);
                    if cancelled.get() {
                        return Err(io::Error::new(
                            io::ErrorKind::Interrupted,
                            "fixture cancelled",
                        ));
                    }
                    Ok(())
                },
                std::future::pending(),
            );
            tokio::pin!(running);
            // The first attempt hits the still-open writer. Poll once to reach
            // the backoff without letting this runtime drive the retry timer.
            assert!(futures_util::poll!(running.as_mut()).is_pending());
            assert_eq!(checks.get(), 1);
            assert!(!marker.exists());
            cancelled.set(cancel_on_backoff);
            drop(writer);

            let result = running.await;
            if cancel_on_backoff {
                assert!(matches!(
                    result,
                    Err(CommandError::NotStarted(error))
                        if error.kind() == io::ErrorKind::Interrupted
                ));
                assert!(!marker.exists());
            } else {
                let output = result.unwrap();
                assert!(output.status.success());
                assert_eq!(output.stdout, b"fixture stdin");
                assert_eq!(fs::read(&marker).unwrap(), b"ran");
                fs::remove_file(marker).unwrap();
            }
            fs::remove_file(path).unwrap();
        }
    }

    #[tokio::test]
    async fn stopping_a_command_kills_and_reaps_it_before_returning() {
        let pid_path = temporary_pid_path("stopped-command");
        let mut command = Command::new("sh");
        command.args([
            "-c",
            "sleep 60 & printf '%s' $! > \"$1\"; wait",
            "stopped-command",
        ]);
        command.arg(&pid_path);
        let child = Mutex::new(None);
        let result = run_command(
            command,
            "run stopped child",
            Duration::from_secs(30),
            None,
            || Ok(()),
            async { *child.lock().unwrap() = Some(wait_for_pid(&pid_path).await) },
        )
        .await;
        let Err(CommandError::Unfinished(error)) = result else {
            panic!("a stopped command must not finish");
        };
        assert!(error.to_string().contains("cancelled while trying"));
        wait_for_process_exit(child.into_inner().unwrap().unwrap()).await;
        let _ = fs::remove_file(pid_path);
    }

    #[tokio::test]
    async fn command_output_is_bounded() {
        let mut command = Command::new("sh");
        command.args(["-c", "head -c 9000000 /dev/zero"]);

        let error =
            output_with_timeout(command, "capture excessive output", Duration::from_secs(5))
                .await
                .unwrap_err();

        assert!(format!("{error:#}").contains("output exceeded"));
    }

    #[test]
    fn blocking_command_output_has_the_same_bound() {
        let head = |bytes: usize| {
            let mut command = StdCommand::new("head");
            command.args(["-c", &bytes.to_string(), "/dev/zero"]);
            output_blocking_with_timeout(&mut command, "read zeros", Duration::from_secs(5))
        };
        let output = head(MAX_COMMAND_OUTPUT_BYTES).expect("output within the bound");
        assert_eq!(output.stdout.len(), MAX_COMMAND_OUTPUT_BYTES);
        let error = head(MAX_COMMAND_OUTPUT_BYTES + 1).unwrap_err();
        assert!(format!("{error:#}").contains("output exceeded"));
    }

    #[tokio::test]
    async fn command_output_drains_large_stdout_and_stderr() {
        let mut command = Command::new("sh");
        command.args([
            "-c",
            "yes stdout | head -c 200000; yes stderr | head -c 200000 >&2",
        ]);

        let output = output_with_timeout(command, "collect noisy output", Duration::from_secs(5))
            .await
            .expect("noisy command should complete");

        assert!(output.status.success());
        assert!(output.stdout.len() >= 200_000);
        assert!(output.stderr.len() >= 200_000);
    }

    #[tokio::test]
    async fn default_blocking_timeout_kills_the_process_group() {
        let leader_path = temporary_pid_path("blocking-default-leader");
        let descendant_path = temporary_pid_path("blocking-default-descendant");
        let mut command = StdCommand::new("sh");
        command.args([
            "-c",
            &format!(
                "printf %s $$ > '{}'; sleep 60 & printf %s $! > '{}'; wait",
                leader_path.display(),
                descendant_path.display()
            ),
        ]);
        let started = Instant::now();

        let error = output_blocking(&mut command, "run blocking process tree").unwrap_err();

        assert!(error
            .to_string()
            .contains("timed out after 2000 ms while trying to run blocking process tree"));
        assert!(started.elapsed() < Duration::from_secs(4));
        let leader = fs::read_to_string(&leader_path)
            .expect("leader should record its pid")
            .parse()
            .expect("leader pid should be numeric");
        let descendant = fs::read_to_string(&descendant_path)
            .expect("descendant should record its pid")
            .parse()
            .expect("descendant pid should be numeric");
        wait_for_process_exit(leader).await;
        wait_for_process_exit(descendant).await;
        let _ = fs::remove_file(leader_path);
        let _ = fs::remove_file(descendant_path);
    }

    fn temporary_pid_path(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "computer-use-linux-command-runner-{label}-{}-{}.pid",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ))
    }

    async fn wait_for_pid(path: &PathBuf) -> u32 {
        for _ in 0..100 {
            if let Ok(value) = fs::read_to_string(path) {
                if let Ok(pid) = value.parse() {
                    return pid;
                }
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        panic!("child did not record its pid")
    }

    async fn wait_for_process_exit(pid: u32) {
        for _ in 0..100 {
            if !PathBuf::from(format!("/proc/{pid}")).exists() {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        unsafe {
            libc::kill(pid as i32, libc::SIGKILL);
        }
        panic!("process {pid} was not killed and reaped")
    }
}
