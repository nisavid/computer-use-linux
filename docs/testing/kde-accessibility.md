# Isolated KDE accessibility check

Use this check to observe scoped accessibility through `get_app_state` in a
disposable private KWin/Qt session. It queries a target and a decoy without
using the active desktop. Screenshot, input, installation, and release
qualification need their own evidence.

The supported profile needs Linux, unprivileged Bubblewrap namespaces, KWin's
virtual software-rendered session, `dbus-run-session`, `dbus-daemon`, AT-SPI,
`gdbus`, Python 3.9 or later (the runner uses `Path.is_relative_to`), and
PyQt6. The control has run only on Python 3.14.6.

The runner sets these environment-specific inputs inside the private session
only: `ATSPI_DBUS_IMPLEMENTATION=dbus-daemon` selects the AT-SPI bus daemon,
`QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1` enables the Qt accessibility bridge, and
`org.a11y.Status.IsEnabled` is set to true on the private session bus and read
back. On the host where the method was first observed, the AT-SPI launcher
otherwise chose `dbus-broker`, which exited because it could not open the
journal inside the namespace. `session/preflight.json` records all three
values. They describe this fixture, not every KDE installation; another host
may need different values.

From the reviewed checkout, supply the executable to examine and a new output
directory:

```sh
bash scripts/kde_accessibility_test.sh /absolute/path/to/computer-use-linux /absolute/path/to/new-evidence-directory
```

The harness snapshots its inputs, creates private runtime and bus endpoints,
replaces the caller's standard input with `/dev/null`, closes any other
descriptor the caller left open, verifies both before starting the private
session, and runs the executable only inside the namespace. The checked
descriptor identities remain in `session/preflight.json`.
Preserve the output directory, the checkout revision, and the executable
digest with the result. An existing output directory is an error.

A pass requires two scoped, untruncated accessibility trees. Each must contain
its own fixture field, reachable from a checked application root, and exclude
the other fixture's field; each text copy of the result must match its
structured state.

The harness writes these files in the output directory, which the executable
cannot reach:

- `exit`: the harness exit status, written last, after the sandbox command
  ends or when the harness stops before starting it.
- `cleanup.json`: the same status and whether the sandbox command was reaped.
  A run whose sandbox command was not reaped is never recorded as a pass.
- `invocation.json`: arguments, input digests, and host namespace identities.
- `executable`, `runner.py` (from `scripts/kde_accessibility.py`), `invoke.sh`
  (from `scripts/kde_accessibility_test.sh`), `passwd`, and `group`: the input
  snapshots.

`run.log` also sits in the output directory, but it holds the sandbox's
standard output and error. The executable can rewrite its content and change
its mode, timestamps, and extended attributes, so read it like the `session`
files.

The runner writes the rest in its `session` subdirectory, the only directory
in which the executable can create files:

- `preflight.json`: private namespaces, standard input, inherited descriptors
  (none), bus, Wayland, and accessibility sockets, and the
  environment-specific inputs above.
- `mcp.stdin`, `mcp.stdout`, `initialize.json`, `result.json`, and
  `decoy-result.json`: the request and response frames.
- `assertions.json`: `status` is `pass` only when both trees validated and
  every owned child shut down cleanly; otherwise it holds the observation
  `error` or a `cleanup_error` naming the children that did not. A clean
  shutdown means the child was reaped without SIGKILL and exited with its
  expected status: the executable and the Qt fixtures exit 0 or die by SIGTERM
  (return code -15), and KWin, which handles SIGTERM itself, exits 0, 15, or
  -15. A crash or any other status during shutdown fails the run.
- `children-cleanup.json`: each owned child's stop action and return code.
- `session-exit.json`: the private session's exit status.
- the `a11y-*` bus call replies and per-process `.stdout` and `.stderr` logs.

The harness exits 0 only on a pass; the exit status and `exit` are the
verdict. The executable could alter the `session` files while it runs, so they
explain the verdict but do not prove it: the runner decides from the responses
in memory. Read `session` without following links or opening special files in
it. If the executable, the runner, `bwrap`, `timeout`, or `python3` is missing,
the harness exits 1 before it creates the output directory. The sandbox is
stopped after 60 seconds; a passing run takes a few seconds. A terminating
signal that the harness traps takes effect once the sandbox command ends, so
cancelling can take up to about a minute. Other signals are not deferred.
SIGKILL, the fault signals (SEGV, BUS, FPE, ILL), and signals 32 and 33, which
the C library reserves, end the harness at once: it leaves no records, or
records a non-zero status as not reaped, while the sandbox may run for up to
about a minute more. SIGSTOP and the terminal stop signals suspend the
harness; once resumed, it records the true result. A signal ignored when the
harness starts stays ignored. No signal turns a failed or unfinished run into
a recorded pass.

Run the controlled response checks from the same checkout using another new
output directory:

```sh
python3 -I -B tests/kde_accessibility_harness_test.py /absolute/path/to/new-control-directory
```

The test requires a working private session. It supplies task-owned pipe and
pseudoterminal endpoints as caller input, checks that the sandbox observes
`/dev/null`, and proves that a non-`/dev/null` descriptor is rejected before
the session spawn hook; that case is judged from its `stderr` and recorded in
`completion.json`. The session cases check a scoped pair, an extraction
failure, a wrong target, a foreign field, a field detached from the
application root, a text copy that differs from the structured state, a target
fixture that dies during shutdown, an executable that leaves links, FIFOs, or
directories at `exit`, `cleanup.json`, and `run.log` in `session`, a hangup
sent to the harness while the sandbox runs, and a caller that leaves a
directory descriptor open, which no sandbox process may hold; the foreign
field is the negative control that proves a cross-target result fails. In
every session case the sandbox must observe no inherited descriptor. Each
failing session case must fail in the harness's `assertions.json` with its own
error, or, for the shutdown case, with a `cleanup_error` naming only
`CulTarget`; a failure for any other reason fails the control. In every
session case a host file outside the output directory must stay unchanged, and
`exit` and `cleanup.json` must be regular files, written after the runner's
verdict, that record the harness exit; the hangup case must exit 129. Each
session case may take up to 70 seconds once the harness is running; the hangup
case first waits up to 60 seconds for the private session to be ready. A
missing prerequisite or an unanswered fake is not a behavioral pass. The
control passed only when it exits 0, prints its `PASS` line, and leaves
`completion.json` with `status` `pass` and each case's observed result; that
file is written after every case's assertions. A case's `exit` file in the
control directory is written before its assertions and does not prove
completion. This control does not replace an observation using the candidate
executable.

Both live requests set `include_screenshot` to `false`. A null screenshot in
the result does not prove that no incidental capture was attempted. The check
establishes scoped accessibility only for the recorded executable and private
fixture; preserve any failure and cleanup evidence without inferring broader
desktop support.

This procedure succeeds a task-local paired observation that followed the
failed `dbus-broker` attempt. Those records are kept outside the repository as
historical evidence; their paths and runner are not part of this procedure.
