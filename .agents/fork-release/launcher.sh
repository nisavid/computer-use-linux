#!/bin/sh
# Fork release launcher for the computer-use-linux plugin in Claude Code and
# Codex. It downloads the one runtime named by this package's bundled pin from
# the fork's immutable release asset, verifies that pin before every execution,
# including cache reuse, and then execs the server. A missing or malformed pin,
# wrong bytes, a failed download, or another version never falls back to an
# unverified executable. stdout is left to the MCP stream; messages go to stderr.
set -eu

version=@FULL_VERSION@
asset=computer-use-linux-x86_64-unknown-linux-gnu
runtime_url=@RUNTIME_URL@

say() {
  echo "computer-use-linux plugin: $*" >&2
}

# Supported local test override: run a trusted local build instead. It skips
# the pin, download, and cache, so nothing observed through it qualifies this
# launcher or the released runtime.
if [ -n "${COMPUTER_USE_LINUX_BIN:-}" ]; then
  exec "$COMPUTER_USE_LINUX_BIN" "$@"
fi

case "$(uname -s)" in
  Linux) ;;
  *)
    say "unsupported platform: $(uname -s). This plugin only supports Linux."
    exit 64
    ;;
esac

case "$(uname -m)" in
  x86_64 | amd64) ;;
  *)
    say "unsupported CPU architecture: $(uname -m). This release supports x86_64 only."
    exit 64
    ;;
esac

pins="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/release-sha256.txt"

# The pin file holds exactly one record: "<version> <sha256> <asset>".
pinned_digest() {
  if [ ! -f "$pins" ]; then
    say "missing release pin file"
    return 1
  fi
  count=0
  found=
  while IFS= read -r record || [ -n "$record" ]; do
    count=$((count + 1))
    pin_version=${record%% *}
    remainder=${record#* }
    digest=${remainder%% *}
    pin_asset=${remainder#* }
    if [ "$pin_version" != "$version" ]; then
      say "release pin is for another version"
      return 1
    fi
    case "$digest" in
      *[!a-f0-9]*) say "invalid release pin digest"; return 1 ;;
    esac
    if [ "${#digest}" -ne 64 ] || [ "$pin_asset" != "$asset" ] ||
      [ "$record" != "$pin_version $digest $pin_asset" ]; then
      say "invalid release pin record"
      return 1
    fi
    found=$digest
  done < "$pins"
  if [ "$count" -ne 1 ] || [ -z "$found" ]; then
    say "release pin file must hold exactly one record for $asset"
    return 1
  fi
  printf '%s\n' "$found"
}

expected=$(pinned_digest)

if [ -n "${COMPUTER_USE_LINUX_DOWNLOAD_BASE:-}" ]; then
  # Download-base override (`<base>/<asset>`) for mirrors and local tests; the bundled pin still decides.
  runtime_url="$COMPUTER_USE_LINUX_DOWNLOAD_BASE/$asset"
fi

cache_root="${XDG_CACHE_HOME:-$HOME/.cache}/computer-use-linux/plugin"
# Key the cache by digest: different bytes never share a path, even when an
# upstream launcher caches the same version number.
cache_dir="$cache_root/sha256-$expected"
binary="$cache_dir/computer-use-linux"

fetch() {
  case "$1" in [hH][tT][tT][pP][sS]://*) ;; *) say "release downloads must use HTTPS"; return 1 ;; esac
  if ! command -v curl >/dev/null 2>&1; then
    say "curl is required for HTTPS-only release downloads"
    return 1
  fi
  curl --proto '=https' --proto-redir '=https' -fsSL --show-error --retry 2 -o "$2" "$1"
}

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

install_release() {
  mkdir -p "$cache_root"
  tmp=$(mktemp -d "$cache_root/.download.XXXXXX")
  trap 'rm -rf "$tmp"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  say "downloading $asset v$version"
  if ! fetch "$runtime_url" "$tmp/computer-use-linux"; then
    say "download failed for $asset v$version; nothing was executed"
    exit 1
  fi
  actual=$(sha256 "$tmp/computer-use-linux")
  if [ "$expected" != "$actual" ]; then
    say "sha256 mismatch for $asset: expected $expected, got $actual"
    exit 1
  fi
  chmod 0755 "$tmp/computer-use-linux"

  # Concurrent first starts each stage their own copy; rename keeps the swap atomic.
  mkdir -p "$cache_dir"
  mv -f "$tmp/computer-use-linux" "$binary"
  rm -rf "$tmp"
  trap - EXIT INT TERM
}

if [ ! -x "$binary" ]; then
  install_release
fi

# Verify again on every start, including a cache hit, before executing.
if [ "$(sha256 "$binary")" != "$expected" ]; then
  say "sha256 mismatch in cached runtime; remove $cache_dir and retry"
  exit 1
fi

# Mark this runtime live; drop digests unused for 30 days and staging dirs left
# by a killed download. Other launchers' cache names are left alone.
touch "$cache_dir"
find "$cache_root" -mindepth 1 -maxdepth 1 \
  \( \( -name 'sha256-*' ! -path "$cache_dir" -mtime +30 \) -o \( -name '.download.*' -mmin +60 \) \) \
  -exec rm -rf {} + 2>/dev/null || true

exec "$binary" "$@"
