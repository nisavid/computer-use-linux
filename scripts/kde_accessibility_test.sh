#!/usr/bin/env bash
# Opt-in private KWin/Qt accessibility pair; the evidence directory must be new.
set -euo pipefail
if [[ $# != 2 ]]; then
  echo "usage: $0 EXECUTABLE NEW_EVIDENCE_DIRECTORY" >&2
  exit 2
fi
binary=$(realpath -- "$1")
helper=$(dirname -- "$(realpath -- "$0")")/kde_accessibility.py
[[ -f "$binary" && -x "$binary" && -f "$helper" ]]
for tool in bwrap timeout python3; do command -v "$tool" >/dev/null; done
out=$(realpath -m -- "$2")
umask 077
mkdir -m 700 -- "$out"
# The executable writes only to $out/session (bound as /out). Everything the
# host writes stays in $out, where the sandbox cannot reach it.
mkdir -m 700 -- "$out/session"
reaped=false
signal=
finish() {
  status=$?
  trap - EXIT
  # A run whose sandbox command was not reaped is never recorded as a pass.
  [[ $reaped == true ]] || status=$((status ? status : 1))
  printf '{"sandbox_command_reaped":%s,"exit":%d}\n' "$reaped" "$status" >"$out/cleanup.json"
  printf '%s\n' "$status" >"$out/exit"
  exit "$status"
}
trap finish EXIT
# Bash runs these handlers only after the foreground command returns, so each
# trapped signal is acted on once the sandbox command has ended. The list is
# every terminating signal bash can trap except the faults; the documentation
# says what the others do.
for name in HUP INT QUIT TRAP ABRT USR1 USR2 PIPE ALRM TERM STKFLT XCPU XFSZ \
            VTALRM PROF IO PWR SYS; do
  if ! number=$(kill -l "$name" 2>/dev/null); then
    [[ $name == STKFLT ]] || exit 2  # only STKFLT is absent on some architectures
    continue
  fi
  trap "signal=$((128 + number))" "$name"
done
for ((number = $(kill -l RTMIN); number <= $(kill -l RTMAX); number++)); do
  trap "signal=$((128 + number))" "$number"
done
python3 -I -B - "$binary" "$helper" "$out" "$(realpath -- "$0")" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

binary, helper, out, launcher = map(Path, sys.argv[1:])
for source, name in ((binary, "executable"), (helper, "runner.py"),
                     (launcher, "invoke.sh")):
    shutil.copyfile(source, out / name)
    (out / name).chmod(0o500)
(out / "passwd").write_text("root:x:0:0:fixture:/tmp:/bin/sh\n")
(out / "group").write_text("root:x:0:\n")
record = {
    "executable": str(binary), "evidence_directory": str(out),
    "launcher": str(launcher), "arguments": [str(binary), str(out)],
    "launcher_sha256": hashlib.sha256((out / "invoke.sh").read_bytes()).hexdigest(),
    "started_unix": time.time(),
    "executable_sha256": hashlib.sha256((out / "executable").read_bytes()).hexdigest(),
    "runner_sha256": hashlib.sha256((out / "runner.py").read_bytes()).hexdigest(),
    "host_namespaces": {
        name: os.readlink("/proc/self/ns/" + name)
        for name in ("user", "mnt", "pid", "net", "ipc")
    },
}
(out / "invocation.json").write_text(json.dumps(record, indent=2) + "\n")
PY
status=0
aliases=()
for libpath in /lib /lib64; do
  if [[ -L "$libpath" ]]; then
    aliases+=(--symlink "$(readlink -- "$libpath")" "$libpath")
  elif [[ -d "$libpath" ]]; then
    aliases+=(--ro-bind "$libpath" "$libpath")
  elif [[ -e "$libpath" ]]; then
    echo "unsupported library path: $libpath" >&2
    exit 2
  fi
done
# Close every descriptor the caller left open: the executable could reopen one
# through /proc. Descriptors bash keeps for itself are close-on-exec.
for path in "/proc/$$/fd/"*; do
  fd=${path##*/}
  flags=
  while read -r key value; do
    if [[ $key == flags: ]]; then flags=$value; fi
  done 2>/dev/null <"/proc/$$/fdinfo/$fd" || continue
  if ((fd > 2)) && [[ -n $flags ]] && ! ((8#$flags & 8#2000000)); then
    exec {fd}>&-
  fi
done
[[ -z $signal ]] || exit "$signal"
timeout --kill-after=3s 60s bwrap \
  --unshare-user --uid 0 --gid 0 --unshare-pid --unshare-net --unshare-ipc \
  --unshare-uts --die-with-parent --new-session --clearenv \
  --setenv PATH /usr/bin --setenv LANG C.UTF-8 \
  --ro-bind /usr /usr --symlink usr/bin /bin "${aliases[@]}" \
  --proc /proc --dev /dev --tmpfs /tmp --dir /run --dir /etc \
  --ro-bind "$out/passwd" /etc/passwd --ro-bind "$out/group" /etc/group \
  --bind "$out/session" /out --ro-bind "$out/invocation.json" /invocation.json \
  --ro-bind "$out/executable" /cul --ro-bind "$out/runner.py" /runner.py \
  --chdir /tmp /usr/bin/python3 -I -B /runner.py \
  </dev/null >"$out/run.log" 2>&1 || status=$?
reaped=true
[[ -z $signal ]] || exit "$signal"
exit "$status"
