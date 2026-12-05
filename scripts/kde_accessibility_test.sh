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
reaped=false
finish() {
  status=$?
  trap - EXIT
  # The executable can write to $out, so it may have left links, FIFOs, or
  # directories at these names. Remove each entry and create a new file
  # without following links; if that fails, report it and fail.
  python3 -I -B - "$out" "$status" "$reaped" <<'PY' || status=$((status ? status : 1))
import json
import os
import sys

out, status, reaped = sys.argv[1], int(sys.argv[2]), sys.argv[3] == "true"
records = {
    "exit": "%d\n" % status,
    "cleanup.json": json.dumps({"sandbox_command_reaped": reaped, "exit": status}) + "\n",
}
directory = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
failed = False
for name, text in records.items():
    try:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "w") as record:
            record.write(text)
    except OSError as error:
        print("cannot write " + name + ": " + str(error), file=sys.stderr)
        failed = True
sys.exit(1 if failed else 0)
PY
  exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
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
timeout --kill-after=3s 60s bwrap \
  --unshare-user --uid 0 --gid 0 --unshare-pid --unshare-net --unshare-ipc \
  --unshare-uts --die-with-parent --new-session --clearenv \
  --setenv PATH /usr/bin --setenv LANG C.UTF-8 \
  --ro-bind /usr /usr --symlink usr/bin /bin "${aliases[@]}" \
  --proc /proc --dev /dev --tmpfs /tmp --dir /run --dir /etc \
  --ro-bind "$out/passwd" /etc/passwd --ro-bind "$out/group" /etc/group \
  --bind "$out" /out \
  --ro-bind "$out/executable" /out/executable \
  --ro-bind "$out/runner.py" /out/runner.py \
  --ro-bind "$out/invoke.sh" /out/invoke.sh \
  --ro-bind "$out/executable" /cul --ro-bind "$out/runner.py" /runner.py \
  --chdir /tmp /usr/bin/python3 -I -B /runner.py \
  </dev/null >"$out/run.log" 2>&1 || status=$?
reaped=true
exit "$status"
