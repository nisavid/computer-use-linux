# Isolated KDE accessibility check

Use this check to observe scoped accessibility through `get_app_state` in a
disposable private KWin/Qt session. It queries a target and a decoy without
using the active desktop. Screenshot, input, installation, and release
qualification need their own evidence.

The supported profile needs Linux, unprivileged Bubblewrap namespaces, KWin's
virtual software-rendered session, `dbus-run-session`, `dbus-daemon`, AT-SPI,
`gdbus`, Python 3, and PyQt6.

The runner sets these environment-specific inputs inside the private session
only: `ATSPI_DBUS_IMPLEMENTATION=dbus-daemon` selects the AT-SPI bus daemon,
`QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1` enables the Qt accessibility bridge, and
`org.a11y.Status.IsEnabled` is set to true on the private session bus and read
back. On the host where the method was first observed, the AT-SPI launcher
otherwise chose `dbus-broker`, which exited because it could not open the
journal inside the namespace. `preflight.json` records all three values. They
describe this fixture, not every KDE installation; another host may need
different values.

From the reviewed checkout, supply the executable to examine and a new output
directory:

```sh
bash scripts/kde_accessibility_test.sh /absolute/path/to/computer-use-linux /absolute/path/to/new-evidence-directory
```

The harness snapshots its inputs, creates private runtime and bus endpoints,
replaces the caller's standard input with `/dev/null`, verifies that identity
before starting the private session, and runs the executable only inside the
namespace. The checked descriptor identity remains in `preflight.json`.
Preserve the output directory, the checkout revision, and the executable
digest with the result. An existing output directory is an error.

A pass requires two scoped, untruncated accessibility trees. Each must contain
its own fixture field and exclude the other fixture's field. The output
directory holds:

- `invocation.json`: arguments, input digests, and host namespace identities.
- `executable`, `runner.py` (from `scripts/kde_accessibility.py`), `invoke.sh`
  (from `scripts/kde_accessibility_test.sh`), `passwd`, and `group`: the input
  snapshots.
- `preflight.json`: private namespaces, standard input, bus, Wayland, and
  accessibility sockets, and the environment-specific inputs above.
- `mcp.stdin`, `mcp.stdout`, `initialize.json`, `result.json`, and
  `decoy-result.json`: the request and response frames.
- `assertions.json`: `status` is `pass` only when both trees validated and
  every owned child shut down cleanly; otherwise it holds the observation
  `error` or a `cleanup_error` naming the children that did not. A clean
  shutdown means the child was reaped without SIGKILL and exited with its
  expected status: the executable and the Qt fixtures exit 0 or die by SIGTERM
  (return code -15), and KWin, which handles SIGTERM itself, exits with status
  15. A crash or any other status during shutdown fails the run.
- `children-cleanup.json`, `session-exit.json`, `cleanup.json`, and `exit`:
  process cleanup and exit status.
- `run.log`, the `a11y-*` bus call replies, and per-process `.stdout` and
  `.stderr` logs.

The harness exits 0 only on a pass. A process exit or readiness flag alone
does not prove that the expected trees were returned; check `assertions.json`.
If the executable, the runner, `bwrap`, `timeout`, or `python3` is missing, the
harness exits 1 before it creates the output directory. The sandbox is stopped
after 60 seconds; a passing run takes a few seconds.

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
failure, a wrong target, a foreign field, and a target fixture that dies during
shutdown; the foreign field is the negative control that proves a
cross-target result fails. Each failing session case must fail in the
harness's `assertions.json` with its own error, or, for the shutdown case,
with a `cleanup_error` naming only `CulTarget`; a failure for any other reason
fails the control. Each session case may take up to 70 seconds. A missing
prerequisite or an unanswered fake is not a behavioral pass. The control
passed only when it exits 0, prints its `PASS` line, and leaves
`completion.json` with `status`
`pass` and each case's observed result; that file is written after every
case's assertions. A case's `exit` file is written before its assertions and
does not prove completion. This control does not replace an observation using
the candidate executable.

Both live requests set `include_screenshot` to `false`. A null screenshot in
the result does not prove that no incidental capture was attempted. The check
establishes scoped accessibility only for the recorded executable and private
fixture; preserve any failure and cleanup evidence without inferring broader
desktop support.

This procedure succeeds a task-local paired observation that followed the
failed `dbus-broker` attempt. Those records are kept outside the repository as
historical evidence; their paths and runner are not part of this procedure.
