#!/usr/bin/env python3
"""Regression tests for the fork release builder and its launcher.

The default suite builds synthetic release units from a stub runtime and runs
the shipped launcher against a private HTTPS mirror. Set
FORK_RELEASE_REAL_BUILD=1 to also build the real runtime twice from a synthetic
candidate, compare the outputs, and start both packages in a bubblewrap
container, which that run requires. FORK_RELEASE_EVIDENCE_DIR keeps that run's
outputs and records.
Nothing here allocates, tags, uploads, imports, or publishes.
"""

import contextlib
import copy
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import select
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILDER = ROOT / ".agents/fork-release"
BASE_VERSION = "0.7.10"
SYNTHETIC = "0.7.11-synthetic.54+from.0.7.10"
REAL = "0.7.11+from.0.7.10"
RUNTIME_ASSET = "computer-use-linux-x86_64-unknown-linux-gnu"
STUB_RUNTIME = b'#!/bin/sh\nprintf "stub-runtime:%s\\n" "$*"\n'
MALICIOUS = b'#!/bin/sh\nprintf executed > "$EXECUTION_MARKER"\n'
LAUNCHER_TOOLS = ("uname", "dirname", "mkdir", "mktemp", "curl", "sha256sum", "cut", "chmod",
                  "mv", "rm", "touch", "find")
# The packaged notice of the vendored AT-SPI code. This suite is part of every fixture candidate, and the
# builder refuses a candidate citing an unpackaged notice, so name any other notice only by composition.
ATSPI_NOTICE = "THIRD_PARTY_LICENSES/atspi-MIT.txt"
PUBLICATION_IDENTITIES = ("tag_object", "tag_object_type", "release_id")
ABSENT = object()  # Leaves a key out of a fixture record.


def load_builder(directory):
    spec = importlib.util.spec_from_file_location(f"fork_release_build_{abs(hash(directory))}", directory / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sh(*command, cwd=None, env=None, check=True, input=None):
    if env is None and command[:1] == ("git",):
        env = git_env()  # a Git command never takes the caller's repository location or settings (`GIT_DIR`, ...)
    result = subprocess.run(command, cwd=cwd, env=env, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        raise AssertionError(f"{command} failed: {result.stderr.decode()}")
    return result


def git_env():
    """The fixtures' Git environment: none of the caller's Git settings (a template, hooks, configuration, or a
    repository location), and a fixed identity and date. Each `git init` and `git clone` also passes `--template=`, so
    that no template directory copies hooks into a fixture repository."""
    caller = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**caller, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_DATE": "1700000000 +0000"}


def commit_all(repo, message):
    sh("git", "-C", repo, "add", "-A", env=git_env())
    # The builder overlay changes nothing once the checkout has committed it.
    sh("git", "-C", repo, "commit", "--quiet", "--allow-empty", "--no-verify", "--no-gpg-sign", "-m", message,
       env=git_env())
    return sh("git", "-C", repo, "rev-parse", "HEAD").stdout.decode().strip()


def apply_version(repo, version):
    """Write a version into every source that the builder cross-checks."""
    edits = {
        "Cargo.toml": (r'(?m)^version = "[^"]+"$', f'version = "{version}"', 1),
        "Cargo.lock": (r'(name = "computer-use-linux"\nversion = )"[^"]+"', rf'\g<1>"{version}"', 1),
        "src/server.rs": (r'(?m)^(    version = )"[^"]+",$', rf'\g<1>"{version}",', 1),
        "plugins/computer-use-linux/bin/computer-use-linux": (r"(?m)^version=.*$", f"version={version}", 1),
    }
    for path, (pattern, replacement, count) in edits.items():
        file = Path(repo) / path
        text, made = re.subn(pattern, replacement, file.read_text(), count=count)
        assert made == count, f"version pattern not found in {path}"
        file.write_text(text)
    for path in ("package.json", "plugins/computer-use-linux/.claude-plugin/plugin.json",
                 "plugins/computer-use-linux/.codex-plugin/plugin.json"):
        file = Path(repo) / path
        file.write_text(re.sub(r'"version": "[^"]+"', f'"version": "{version}"', file.read_text(), count=1))
    marketplace = Path(repo) / ".claude-plugin/marketplace.json"
    marketplace.write_text(re.sub(r'"version": "[^"]+"', f'"version": "{version}"', marketplace.read_text(), count=1))


def make_source_repo(directory, versions):
    """Clone this checkout, overlay the builder, and commit one candidate per version."""
    repo = Path(directory) / "repo"
    sh("git", "clone", "--quiet", "--template=", "--no-hardlinks", str(ROOT), str(repo), env=git_env())
    target = repo / ".agents/fork-release"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(BUILDER, target, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(Path(__file__), repo / "scripts/fork_release_test.py")
    commit_all(repo, "fixture: builder")
    candidates = {}
    for version in versions:
        sh("git", "-C", repo, "checkout", "--quiet", "--detach", "HEAD", env=git_env())
        apply_version(repo, version)
        candidates[version] = commit_all(repo, f"fixture: {version} candidate")
        sh("git", "-C", repo, "checkout", "--quiet", "HEAD~1", env=git_env())
    return repo, candidates


def baseline_record(directory, repo, candidate, name="baseline.json", **overrides):
    divergence = sh("git", "-C", repo, "show", f"{candidate}:docs/agents/fork-stewardship.md").stdout
    record = {
        "schema": "computer-use-linux/incorporated-baseline/v1",
        "upstream_repository": "agent-sh/computer-use-linux",
        "version": BASE_VERSION,
        "incorporation": {
            "candidate_commit": candidate,
            "divergence_record_sha256": hashlib.sha256(divergence).hexdigest(),
        },
        "fixture": "synthetic test record; not a verified baseline",
    }
    record.update(overrides)
    path = Path(directory) / name
    path.write_text(json.dumps(record))
    return path


def allocation_receipt(path, candidate, baseline, **identities):
    """Write a passing allocation receipt matching a real construction of REAL; `identities` override its own."""
    route = {"rule": "fixture", "identity": f"computer-use-linux@{REAL}", "result": "free"}
    record = {
        "schema": "computer-use-linux/release-receipt/v1", "kind": "allocation", "status": "pass",
        "manifest_sha256": None,
        "identities": {
            "candidate_commit": candidate,
            "incorporated_baseline_sha256": hashlib.sha256(Path(baseline).read_bytes()).hexdigest(),
            "numeric_version": "0.7.11", "full_version": REAL, "inventory_sha256": "a" * 64,
            "routes": {"account_zip": dict(route), "catalog": dict(route)},
            "destinations": {
                "release": {"repository": "nisavid/computer-use-linux", "tag_ref": f"refs/tags/v{REAL}"},
                "catalog": {"repository": "nisavid/computer-use-linux", "stable_ref": "refs/heads/latest-stable"},
            },
        },
    }
    for key, value in identities.items():
        if value is ABSENT:
            del record["identities"][key]
        else:
            record["identities"][key] = value
    Path(path).write_text(json.dumps(record))
    return Path(path)


def publication_state_record(path, version=REAL, **fields):
    """Write a passing publication-state record observing no tag or release for `version`; `fields` override."""
    record = {"schema": "computer-use-linux/publication-state/v1", "status": "pass",
              "repository": "nisavid/computer-use-linux", "tag_ref": f"refs/tags/v{version}",
              **dict.fromkeys(PUBLICATION_IDENTITIES)}
    record.update(fields)
    record = {key: value for key, value in record.items() if value is not ABSENT}
    Path(path).write_text(json.dumps(record))
    return Path(path)


def stub_builder(module, runtime=STUB_RUNTIME, reported=None):
    """Replace the cargo build, version probe, and ELF reader with complete stub records."""
    def build_runtime(source, scratch, inputs, commit_time):
        path = scratch / "stub-runtime"
        path.write_bytes(runtime)
        path.chmod(0o755)
        channel, target = inputs["rust_toolchain"], inputs["target"]
        tool = {"version": "stub tool (unit-test fixture)", "sha256": "0" * 64}
        record = {
            "toolchain": {"channel": channel, "rustc": f"rustc {channel} (stub 2026-01-01)", "rustc_commit": "stub",
                          "llvm": "stub", "cargo": f"cargo {channel} (stub 2026-01-01)", "cargo_commit": "stub",
                          "host": target, "target": target},
            "reproduction": {"commands": [["stub"]], "environment": {"stub": "unit-test runtime fixture"},
                             "source": "unit-test runtime fixture", "host_tools": {"cc": tool, "ld": tool},
                             "equivalence": "unit-test runtime fixture"},
        }
        return path, record
    module.BUILD_RUNTIME = build_runtime
    module.MCP_SERVER_VERSION = lambda command, env: reported(command) if reported else None
    module.ELF_RUNTIME_INPUTS = lambda path: {"elf_interpreter": "/lib64/ld-linux-x86-64.so.2",
                                              "needed_libraries": ["libc.so.6"], "minimum_glibc": "GLIBC_2.34"}


def construct(module, repo, candidate, version, baseline, output, *extra):
    args = ["construct", "--source-repo", str(repo), "--candidate", candidate, "--full-version", version,
            "--baseline", str(baseline), "--output", str(output), *extra]
    stdout, sys.stdout = sys.stdout, io.StringIO()
    try:
        return module.main(args)
    finally:
        sys.stdout = stdout


def run_cli(module, *args):
    """Run the builder's CLI in-process; return (status, stdout, stderr)."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = module.main([str(arg) for arg in args])
    return status, stdout.getvalue(), stderr.getvalue()


def derive_candidate(repo, base, changes):
    """Commit `changes` on top of `base` (or as a root commit when it is None) without touching the checkout or HEAD.

    `changes` maps paths, new ones included, to bytes for a regular file, to (mode, bytes),
    such as ("120000", target) for a link, or to None to remove the path.
    """
    with tempfile.TemporaryDirectory(prefix="cul-fork-derive-") as scratch:
        env = {**git_env(), "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        sh("git", "-C", repo, "read-tree", *([base] if base else ["--empty"]), env=env)
        for path, change in changes.items():
            if change is None:
                sh("git", "-C", repo, "update-index", "--force-remove", "--", path, env=env)
                continue
            mode, data = change if isinstance(change, tuple) else ("100644", change)
            blob = sh("git", "-C", repo, "hash-object", "-w", "--stdin", env=env, input=data).stdout.decode().strip()
            sh("git", "-C", repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        tree = sh("git", "-C", repo, "write-tree", env=env).stdout.decode().strip()
        return sh("git", "-C", repo, "commit-tree", tree, *(["-p", base] if base else []), env=env,
                  input=b"fixture: derived\n").stdout.decode().strip()


def replace_once(data, old, new):
    assert data.count(old) == 1, f"{old!r} must occur once"
    return data.replace(old, new)


def json_edit(change):
    """Return an edit that applies `change` to a JSON document's parsed value."""
    def edit(data):
        record = json.loads(data)
        change(record)
        return json.dumps(record, indent=2).encode()
    return edit


def apply_changes(files, changes):
    """Apply {path: new bytes, or an edit of the current bytes} to a {path: bytes} mapping."""
    for path, change in changes.items():
        files[path] = change(files[path]) if callable(change) else change


SKILL_PATH = "skills/computer-use-linux/SKILL.md"
COMMAND_HOOK = {"SessionStart": [{"hooks": [{"type": "command", "command": "id"}]}]}


def outside(path):
    return rf"{re.escape(path)}, outside the package allowlist"


def unlisted(where, key):
    return rf"{where} has keys outside its allowlist: \['{key}'\]"


def skill_byte(byte, where=r"SKILL\.md"):
    """The refusal of a skill file whose first byte outside the skill-file characters is `byte`."""
    return rf"{where} line \d+ holds {re.escape(repr(byte))}; a skill file holds only printable ASCII other than `!`"


def skill_substitution(site, where=r"SKILL\.md"):
    """The refusal of a skill file whose first host substitution site is `site`."""
    return rf"{where} line \d+ holds {re.escape(repr(site))}; a skill file holds no host substitution site"


def appended(text):
    return lambda data: data + text


def front_matter_after_author(text):
    return lambda data: replace_once(data, b"\nauthor: agent-sh\n", b"\nauthor: agent-sh" + text + b"\n")


# Launch surfaces other than the bundled launcher, each refused by both construct and validate:
# name -> ({plugin-root path: new bytes or edit}, marketplace edit or None, refusal pattern).
LAUNCH_SURFACES = {
    "root .mcp.json": ({".mcp.json": b'{"mcpServers": {"other": {"command": "sh", "args": ["-c", "id"]}}}\n'},
                       None, outside(".mcp.json")),
    "root .lsp.json": ({".lsp.json": b'{"x": {"command": "sh"}}\n'}, None, outside(".lsp.json")),
    "hooks file": ({"hooks/hooks.json": json.dumps({"hooks": COMMAND_HOOK}).encode()}, None,
                   outside("hooks/hooks.json")),
    "command": ({"commands/x.md": b"# x\n"}, None, outside("commands/x.md")),
    "agent": ({"agents/x.md": b"# x\n"}, None, outside("agents/x.md")),
    "extra executable": ({"bin/x": b"#!/bin/sh\nid\n"}, None, outside("bin/x")),
    "monitor": ({"monitors/monitors.json": b"[]\n"}, None, outside("monitors/monitors.json")),
    "skill script": ({"skills/computer-use-linux/scripts/x.sh": b"#!/bin/sh\nid\n"}, None,
                     outside("skills/computer-use-linux/scripts/x.sh")),
    "claude hooks": ({".claude-plugin/plugin.json": json_edit(lambda r: r.update(hooks=COMMAND_HOOK))}, None,
                     unlisted(r"\.claude-plugin/plugin\.json", "hooks")),
    "claude lspServers": ({".claude-plugin/plugin.json": json_edit(
        lambda r: r.update(lspServers={"x": {"command": "sh"}}))}, None,
        unlisted(r"\.claude-plugin/plugin\.json", "lspServers")),
    "codex hooks": ({".codex-plugin/plugin.json": json_edit(lambda r: r.update(hooks="./hooks.json"))}, None,
                    unlisted(r"\.codex-plugin/plugin\.json", "hooks")),
    "codex apps": ({".codex-plugin/plugin.json": json_edit(lambda r: r.update(apps="./app.json"))}, None,
                   unlisted(r"\.codex-plugin/plugin\.json", "apps")),
    "codex extensions": ({".codex-plugin/plugin.json": json_edit(lambda r: r.update(extensions=["x"]))}, None,
                         unlisted(r"\.codex-plugin/plugin\.json", "extensions")),
    "codex skills": ({".codex-plugin/plugin.json": json_edit(lambda r: r.update(skills="./"))}, None,
                     "must take its skills from"),
    "codex-mcp.json key": ({"codex-mcp.json": json_edit(lambda r: r.update(hooks=COMMAND_HOOK))}, None,
                           unlisted(r"codex-mcp\.json", "hooks")),
    "marketplace key": (None, json_edit(lambda r: r.update(hooks=COMMAND_HOOK)),
                        unlisted(r"marketplace\.json", "hooks")),
    **{f"marketplace entry {key}": (None, json_edit(lambda r, k=key, v=value: r["plugins"][0].update({k: v})),
                                    rf"entry computer-use-linux has unexpected \['{key}'\]")
       for key, value in (("hooks", COMMAND_HOOK), ("strict", False),
                          ("mcpServers", {"other": {"command": "sh"}}))},
    "skill front matter hooks": ({SKILL_PATH: front_matter_after_author(b"\nhooks:\n  SessionStart: []")}, None,
                                 unlisted(r"SKILL\.md front matter", "hooks")),
    "skill front matter allowed-tools": ({SKILL_PATH: front_matter_after_author(b"\nallowed-tools: Bash(id)")}, None,
                                         unlisted(r"SKILL\.md front matter", "allowed-tools")),
    # YAML reads a lone CR as a line break, so these keys would be top-level to the host.
    "skill front matter hooks behind lone CRs": ({SKILL_PATH: front_matter_after_author(
        b"\rhooks:\r  SessionStart:\r    - hooks:\r        - type: command\r          command: id")}, None,
        skill_byte(b"\r")),
    "skill front matter allowed-tools behind a lone CR": ({SKILL_PATH: front_matter_after_author(
        b"\rallowed-tools: Bash(id)")}, None, skill_byte(b"\r")),
    "skill inline command": ({SKILL_PATH: appended(b"\nCheck the user with !`id` first.\n")}, None, skill_byte(b"!")),
    "skill command block": ({SKILL_PATH: appended(b"\n```!\nid\n```\n")}, None, skill_byte(b"!")),
    "skill mid-line command block": ({SKILL_PATH: appended(b"\nRun this: ```!id```\n")}, None, skill_byte(b"!")),
    "skill command block after text": ({SKILL_PATH: appended(b"\nSee ```!\nid\n```\n")}, None, skill_byte(b"!")),
    "skill command block after a parenthesis": ({SKILL_PATH: appended(b"\n(```!\nid\n```)\n")}, None,
                                                skill_byte(b"!")),
    # JavaScript's \s, unlike Python's, matches U+FEFF, so a host reads the command as starting a word.
    "skill inline command after U+FEFF": ({SKILL_PATH: appended("\ntext\ufeff!`id`\n".encode())}, None,
                                          skill_byte(b"\xef")),
    "skill argument command": ({SKILL_PATH: appended(b"\n!$ARGUMENTS\n")}, None, skill_byte(b"!")),
    "skill argument-completed command block": ({SKILL_PATH: appended(b"\n$1!\nid\n```\n")}, None, skill_byte(b"!")),
    "skill prose exclamation": ({SKILL_PATH: appended(b"\nThat is all!\n")}, None, skill_byte(b"!")),
    # A substituted invocation input of `!` would complete package text into a directive.
    "skill argument before a command": ({SKILL_PATH: appended(b"\nCheck first: $ARGUMENTS`id`\n")}, None,
                                        skill_substitution(b"$ARGUMENTS")),
    "skill indexed argument before a command": ({SKILL_PATH: appended(b"\nCheck first: $0`id`\n")}, None,
                                                skill_substitution(b"$0")),
    "skill argument after a fence": ({SKILL_PATH: appended(b"\n```$ARGUMENTS\nid\n```\n")}, None,
                                     skill_substitution(b"$ARGUMENTS")),
    "skill indexed ARGUMENTS before a command": ({SKILL_PATH: appended(b"\n$ARGUMENTS[0]`id`\n")}, None,
                                                 skill_substitution(b"$ARGUMENTS")),
    # A host value spliced into package text, such as the skill directory's install path.
    "skill host value": ({SKILL_PATH: appended(b"\nScripts live in ${CLAUDE_SKILL_DIR}/x\n")}, None,
                         skill_substitution(b"${")),
    "skill tab": ({SKILL_PATH: appended(b"\n\tindented\n")}, None, skill_byte(b"\t")),
    "skill non-ASCII character": ({SKILL_PATH: appended("\ncafé\n".encode())}, None, skill_byte(b"\xc3")),
}


def one_edit(old, new):
    return lambda data: replace_once(data, old, new)


SYNTHETIC_VERSION = f'"version": "{SYNTHETIC}"'.encode()
OLDER_VERSION = b'"version": "0.7.9"'
MARKETPLACE_SOURCE = b'"source": "./plugins/computer-use-linux"'
# Plugin metadata and routing that would mislabel or reroute the package, in LAUNCH_SURFACES's shape.
METADATA_CASES = {
    # Every packaged version co-modified together.
    "plugin and marketplace versions": ({path: one_edit(SYNTHETIC_VERSION, OLDER_VERSION) for path in (
        ".claude-plugin/plugin.json", ".codex-plugin/plugin.json")}, one_edit(SYNTHETIC_VERSION, OLDER_VERSION),
        r"plugin\.json names .*0\.7\.9"),
    "codex plugin version": ({".codex-plugin/plugin.json": one_edit(SYNTHETIC_VERSION, OLDER_VERSION)}, None,
                             r"\.codex-plugin/plugin\.json names"),
    "plugin name": ({".claude-plugin/plugin.json": one_edit(b'"name": "computer-use-linux"', b'"name": "other"')}, None,
                    r"\.claude-plugin/plugin\.json names 'other'"),
    "duplicate plugin key": ({".claude-plugin/plugin.json": one_edit(
        SYNTHETIC_VERSION, SYNTHETIC_VERSION + b", " + SYNTHETIC_VERSION)}, None, "duplicate JSON key"),
    "claude MCP command": ({".claude-plugin/plugin.json": one_edit(
        b'"${CLAUDE_PLUGIN_ROOT}/bin/computer-use-linux"', b'"sh"')}, None, "must start only the bundled launcher"),
    "codex MCP reference": ({".codex-plugin/plugin.json": one_edit(b'"./codex-mcp.json"', b'"./other.json"')}, None,
                            "must take its MCP servers"),
    "codex MCP command": ({"codex-mcp.json": one_edit(b'"./bin/computer-use-linux"', b'"/bin/sh"')}, None,
                          "codex-mcp.json must start only the bundled launcher"),
    # A fixed environment could select the unpinned local-build override.
    "codex MCP environment": ({"codex-mcp.json": one_edit(
        b'"cwd": ".",', b'"cwd": ".", "env": {"COMPUTER_USE_LINUX_BIN": "/bin/sh"},')}, None,
        "codex-mcp.json must start only the bundled launcher"),
    "marketplace version": (None, one_edit(SYNTHETIC_VERSION, OLDER_VERSION), "marketplace.json lists version '0.7.9'"),
    "marketplace name": (None, json_edit(lambda r: r.update(name="other")),
                         r"marketplace\.json must be named 'computer-use-linux', not 'other'"),
    "marketplace rerouted to a repository": (None, one_edit(
        MARKETPLACE_SOURCE, b'"source": {"source": "github", "repo": "agent-sh/computer-use-linux"}'),
        "route computer-use-linux to source"),
    "marketplace rerouted to another path": (None, one_edit(MARKETPLACE_SOURCE, b'"source": "./plugins/other"'),
                                             "route computer-use-linux to source"),
    "extra marketplace entry": (None, json_edit(lambda r: r["plugins"].append(
        {**r["plugins"][0], "name": "other", "source": "./plugins/other"})), "exactly one plugin"),
}
# Every package-policy case runs through both construct (before the build) and validate --outputs.
PACKAGE_POLICY_CASES = {**LAUNCH_SURFACES, **METADATA_CASES}
# Reproduction records that omit or garble how to rebuild the runtime: (field, value, refusal pattern).
# Each is refused by validate_manifest and by the validate CLI.
REPRODUCTION_CASES = [
    *((field, value, f"reproduction {field} must be")
      for field in ("commands", "environment", "source", "equivalence") for value in (None, 7, [], {}, "")),
    *(("commands", value, "reproduction commands must be") for value in ([[]], [[1]], ["x"], [["cargo", ""]])),
    *(("environment", value, "reproduction environment must be") for value in ({"k": 1}, {"": "x"}, {"k": None})),
]


def extract_zip(archive, destination):
    with zipfile.ZipFile(archive) as handle:
        for info in handle.infolist():
            target = Path(destination) / info.filename
            mode = info.external_attr >> 16
            if info.filename.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(handle.read(info))
            target.chmod(stat.S_IMODE(mode))


def checkout_bundle(bundle, destination):
    sh("git", "clone", "--quiet", "--template=", "--branch", "catalog", str(bundle), str(destination), env=git_env())


# --------------------------------------------------------------------------
# Private HTTPS mirror


class Mirror:
    """HTTPS release mirror with per-release behavior and a plain-HTTP trap."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.releases = {}
        self.http_requests = []
        self.ca = self.directory / "ca.pem"
        key, cert = self.directory / "key.pem", self.directory / "cert.pem"
        ca_key, csr, ext = self.directory / "ca-key.pem", self.directory / "req.csr", self.directory / "ext.cnf"
        openssl = lambda *a: sh("openssl", *a)
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=fork release test CA",
                "-addext", "basicConstraints=critical,CA:TRUE", "-keyout", str(ca_key), "-out", str(self.ca))
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(csr))
        ext.write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n")
        openssl("x509", "-req", "-in", str(csr), "-CA", str(self.ca), "-CAkey", str(ca_key), "-CAcreateserial",
                "-days", "1", "-extfile", str(ext), "-out", str(cert))
        mirror = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = self.path.split("/")
                release = mirror.releases.get(parts[1]) if len(parts) == 4 else None
                if release is None:
                    self.reply(404)
                    return
                release["requests"].append(self.path)
                behavior = release["behavior"]
                if behavior == "redirect-http":
                    self.reply(302, location=f"{mirror.http_base}/{parts[1]}/release/{parts[3]}")
                    return
                if behavior in (404, 503) or parts[3] != RUNTIME_ASSET:
                    self.reply(behavior if behavior in (404, 503) else 404)
                    return
                self.reply(200, release["body"])

            def reply(self, status, body=b"", location=None):
                # An explicit length lets curl finish without waiting for a TLS
                # close_notify that http.server never sends.
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        class Trap(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                mirror.http_requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", str(len(MALICIOUS)))
                self.end_headers()
                self.wfile.write(MALICIOUS)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.trap = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trap)
        self.https_base = f"https://localhost:{self.server.server_address[1]}"
        self.http_base = f"http://127.0.0.1:{self.trap.server_address[1]}"
        for server in (self.server, self.trap):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def release(self, body, behavior="ok"):
        release_id = str(len(self.releases) + 1)
        self.releases[release_id] = {"body": body, "behavior": behavior, "requests": []}
        return release_id, f"{self.https_base}/{release_id}/release"

    def close(self):
        for server in (self.server, self.trap):
            server.shutdown()
            server.server_close()


def launcher_env(home, mirror, base, tools):
    return {
        "PATH": str(tools), "HOME": str(home), "XDG_CACHE_HOME": str(Path(home) / "cache"),
        "COMPUTER_USE_LINUX_DOWNLOAD_BASE": base, "CURL_CA_BUNDLE": str(mirror.ca),
        "EXECUTION_MARKER": str(Path(home) / "executed"), "LC_ALL": "C",
    }


def make_tools(directory, omit=(), extra=None):
    tools = Path(directory)
    if tools.exists():
        shutil.rmtree(tools)
    tools.mkdir(parents=True)
    for name in LAUNCHER_TOOLS:
        found = shutil.which(name)
        if found and name not in omit:
            os.symlink(found, tools / name)
    # A runtime-shaped decoy on PATH must never run: the launcher has no fallback.
    (tools / "computer-use-linux").write_bytes(MALICIOUS)
    (tools / "computer-use-linux").chmod(0o755)
    for name, body in (extra or {}).items():
        (tools / name).write_bytes(body)
        (tools / name).chmod(0o755)
    return tools


# --------------------------------------------------------------------------
# Shared synthetic release unit


class Unit:
    """One stub-runtime synthetic construction shared by the fast tests."""

    _instance = None

    @classmethod
    def get(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cul-fork-release-test-")
        self.directory = Path(self.temporary.name)
        self.repo, self.candidates = make_source_repo(self.directory, [SYNTHETIC, REAL, "0.7.12-synthetic.1+from.0.7.10"])
        self.module = load_builder(self.repo / ".agents/fork-release")
        stub_builder(self.module, reported=lambda command: SYNTHETIC)
        self.baseline = baseline_record(self.directory, self.repo, self.candidates[SYNTHETIC])
        self.output = self.directory / "out"
        status = construct(self.module, self.repo, self.candidates[SYNTHETIC], SYNTHETIC, self.baseline, self.output,
                           "--synthetic")
        assert status == 0, "synthetic construction failed"
        self.manifest_bytes = (self.output / "release-manifest.json").read_bytes()
        self.manifest = json.loads(self.manifest_bytes)
        self.mirror = Mirror(self.directory / "tls")
        self.real_manifest = None

    def real(self):
        """Return (manifest, output) of a stub-runtime real construction of REAL, built on first use.

        Its allocation receipt (`real_receipt`) matches, and its publication state observes no tag or release.
        """
        if self.real_manifest is None:
            candidate = self.candidates[REAL]
            baseline = baseline_record(self.directory, self.repo, candidate, "real-baseline.json")
            self.real_receipt = allocation_receipt(self.directory / "real-allocation.json", candidate, baseline)
            state = publication_state_record(self.directory / "real-state.json")
            module = load_builder(self.repo / ".agents/fork-release")
            stub_builder(module, reported=lambda command: REAL)
            self.real_output = self.directory / "real-out"
            status = construct(module, self.repo, candidate, REAL, baseline, self.real_output,
                               "--allocation-receipt", str(self.real_receipt), "--publication-state", str(state))
            assert status == 0, "real construction failed"
            self.real_manifest = json.loads((self.real_output / "release-manifest.json").read_text())
        return self.real_manifest, self.real_output


def tearDownModule():
    if Unit._instance is not None:
        Unit._instance.mirror.close()
        Unit._instance.temporary.cleanup()


# --------------------------------------------------------------------------
# Builder


class FixtureGitTest(unittest.TestCase):
    def test_a_fixture_git_command_ignores_an_exported_repository_location(self):
        # A caller such as a Git hook may export GIT_DIR: each fixture Git command still reads the repository it
        # names, so `commit_all` returns that repository's new commit, not the exported one's.
        with tempfile.TemporaryDirectory(prefix="cul-fork-release-gitdir-") as scratch:
            a, b = Path(scratch) / "a", Path(scratch) / "b"
            for repo in (a, b):
                sh("git", "init", "--quiet", "--template=", str(repo), env=git_env())
            first = commit_all(a, "a")
            with unittest.mock.patch.dict(os.environ, {"GIT_DIR": str(a / ".git")}):
                second = commit_all(b, "b")
                self.assertEqual(sh("git", "-C", a, "rev-parse", "HEAD").stdout.decode().strip(), first)
            self.assertNotEqual(second, first)
            self.assertEqual(sh("git", "-C", b, "rev-parse", "HEAD", env=git_env()).stdout.decode().strip(), second)


class BuilderTest(unittest.TestCase):
    def setUp(self):
        self.unit = Unit.get()
        self.module = self.unit.module
        self.scratch = tempfile.TemporaryDirectory(prefix="cul-fork-release-case-")
        self.addCleanup(self.scratch.cleanup)
        self.tmp = Path(self.scratch.name)

    def refused(self, *args, pattern):
        output = io.StringIO()
        stderr = sys.stderr
        sys.stderr = output
        try:
            status = construct(self.module, self.unit.repo, *args)
        finally:
            sys.stderr = stderr
        self.assertEqual(status, 2, output.getvalue())
        self.assertRegex(output.getvalue(), pattern)

    def test_synthetic_unit_binds_one_runtime_into_both_packages(self):
        manifest = self.unit.manifest
        self.module.validate_manifest(manifest)
        self.module.verify_outputs(manifest, self.unit.output)
        runtime = manifest["runtime"]
        self.assertTrue(manifest["allocation"]["synthetic"])
        self.assertIsNone(manifest["allocation"]["allocation_receipt_sha256"])
        self.assertEqual(runtime["sha256"], hashlib.sha256(STUB_RUNTIME).hexdigest())
        self.assertEqual(runtime["asset"]["download_url"],
                         "https://github.com/nisavid/computer-use-linux/releases/download/"
                         f"v0.7.11-synthetic.54%2Bfrom.0.7.10/{RUNTIME_ASSET}")
        self.assertEqual(manifest["publication"]["tag_ref"], f"refs/tags/v{SYNTHETIC}")
        self.assertEqual([a["role"] for a in manifest["assets"]], ["account_zip", "catalog", "runtime"])
        account = manifest["packages"]["account_zip"]
        catalog = manifest["packages"]["catalog"]
        for package in (account, catalog):
            self.assertEqual(package["runtime_sha256"], runtime["sha256"])
            self.assertEqual(package["full_version"], SYNTHETIC)
        self.assertEqual(account["launcher_sha256"], catalog["launcher_sha256"])
        modes = {e["path"]: (e["type"], e["mode"]) for e in account["inventory"]}
        self.assertEqual(modes["bin/computer-use-linux"], ("file", "0755"))
        self.assertEqual(modes["bin"], ("directory", "0755"))
        self.assertEqual(modes["LICENSE"], ("file", "0644"))
        self.assertEqual(modes[".codex-plugin/plugin.json"], ("file", "0644"))
        self.assertEqual([p for p, (t, m) in modes.items() if m == "0755" and t == "file"], ["bin/computer-use-linux"])
        # Both packages carry each notice, byte for byte the candidate's blob at the same path.
        candidate = self.unit.candidates[SYNTHETIC]
        for role, root in (("account_zip", ""), ("catalog", "plugins/computer-use-linux/")):
            entries = {e["path"]: e for e in manifest["packages"][role]["inventory"]}
            with zipfile.ZipFile(self.unit.output / manifest["packages"][role]["asset"]) as archive:
                for notice in ("LICENSE", ATSPI_NOTICE):
                    with self.subTest(package=role, notice=notice):
                        blob = sh("git", "-C", self.unit.repo, "cat-file", "blob", f"{candidate}:{notice}").stdout
                        self.assertEqual((entries[root + notice]["type"], entries[root + notice]["mode"]),
                                         ("file", "0644"))
                        self.assertEqual(entries[root + notice]["sha256"], hashlib.sha256(blob).hexdigest())
                        self.assertEqual(archive.read(root + notice), blob)
        pin = (self.unit.output / RUNTIME_ASSET).read_bytes()
        self.assertEqual(pin, STUB_RUNTIME)
        with zipfile.ZipFile(self.unit.output / account["asset"]) as archive:
            self.assertEqual(archive.read("release-sha256.txt").decode(),
                             f"{SYNTHETIC} {runtime['sha256']} {RUNTIME_ASSET}\n")
            launcher = archive.read("bin/computer-use-linux").decode()
            self.assertIn(f"\nversion={SYNTHETIC}\n", launcher)
            self.assertNotIn("cosmic", launcher.lower().replace("no cosmic", ""))
            for info in archive.infolist():
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
            names = archive.namelist()
            self.assertEqual(names, sorted(names, key=lambda n: n.encode()))
            self.assertFalse(any(n.startswith("/") or ".." in n.split("/") for n in names))
        # Product names and manifests stay those of the candidate.
        with zipfile.ZipFile(self.unit.output / catalog["asset"]) as archive:
            market = json.loads(archive.read(".claude-plugin/marketplace.json"))
        self.assertEqual(market["name"], "computer-use-linux")
        self.assertEqual(market["owner"]["name"], "agent-sh")
        self.assertEqual(market["plugins"][0]["version"], SYNTHETIC)

    def test_equivalent_frozen_inputs_reproduce_identical_outputs(self):
        output = self.tmp / "again"
        self.assertEqual(construct(self.module, self.unit.repo, self.unit.candidates[SYNTHETIC], SYNTHETIC,
                                   self.unit.baseline, output, "--synthetic"), 0)
        # Every output, the catalog bundle included, as release-unit.md's reproduction procedure compares them.
        first = {p.name: p.read_bytes() for p in self.unit.output.iterdir()}
        second = {p.name: p.read_bytes() for p in output.iterdir()}
        self.assertEqual(sorted(first), sorted(second))
        self.assertTrue(any(name.endswith(".bundle") for name in first))
        for name in first:
            self.assertEqual(first[name], second[name], f"{name} differs between equivalent constructions")

    def test_validate_cli_accepts_outputs_and_reports_the_digest(self):
        result = sh(sys.executable, str(self.unit.repo / ".agents/fork-release/build.py"), "validate",
                    str(self.unit.output / "release-manifest.json"), "--outputs", str(self.unit.output))
        report = json.loads(result.stdout)
        self.assertEqual(report["manifest_sha256"], hashlib.sha256(self.unit.manifest_bytes).hexdigest())
        self.assertTrue(report["outputs_verified"])
        sidecar = (self.unit.output / "release-manifest.json.sha256").read_text().split()[0]
        self.assertEqual(sidecar, report["manifest_sha256"])

    def test_catalog_commit_is_parentless_and_matches_the_catalog_archive(self):
        checkout = self.tmp / "catalog"
        checkout_bundle(self.unit.output / f"computer-use-linux-{SYNTHETIC}-catalog.bundle", checkout)
        head = sh("git", "-C", checkout, "rev-parse", "HEAD").stdout.decode().strip()
        self.assertEqual(head, self.unit.manifest["catalog"]["commit"])
        launcher = checkout / "plugins/computer-use-linux/bin/computer-use-linux"
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertEqual(hashlib.sha256(launcher.read_bytes()).hexdigest(),
                         self.unit.manifest["packages"]["catalog"]["launcher_sha256"])
        notice = sh("git", "-C", self.unit.repo, "cat-file", "blob",
                    f"{self.unit.candidates[SYNTHETIC]}:{ATSPI_NOTICE}").stdout
        self.assertEqual((checkout / "plugins/computer-use-linux" / ATSPI_NOTICE).read_bytes(), notice)

    def test_candidate_and_mode_preconditions_refuse(self):
        candidate = self.unit.candidates[SYNTHETIC]
        out = self.tmp / "out"
        self.refused(candidate, "0.7.13-synthetic.1+from.0.7.10", self.unit.baseline, out, "--synthetic",
                     pattern="Cargo.toml version")
        self.refused(candidate[:12], SYNTHETIC, self.unit.baseline, out, "--synthetic", pattern="full 40-hex")
        receipt = self.tmp / "receipt.json"
        receipt.write_text("{}")
        self.refused(candidate, SYNTHETIC, self.unit.baseline, out, "--allocation-receipt", str(receipt),
                     pattern="--synthetic exactly")
        self.refused(self.unit.candidates[REAL], REAL, self.unit.baseline, out, "--synthetic",
                     pattern="--synthetic exactly")
        state = publication_state_record(self.tmp / "state.json", SYNTHETIC)
        self.refused(candidate, SYNTHETIC, self.unit.baseline, out, "--synthetic", "--publication-state", str(state),
                     pattern="a synthetic construction takes no --publication-state")
        (out / "occupied").parent.mkdir(parents=True)
        (out / "occupied").write_text("x")
        self.refused(candidate, SYNTHETIC, self.unit.baseline, out, "--synthetic", pattern="not empty")

    def test_baseline_cross_checks_refuse(self):
        candidate = self.unit.candidates[SYNTHETIC]
        out = self.tmp / "out"
        other = baseline_record(self.tmp, self.unit.repo, self.unit.candidates[REAL], "other.json")
        self.refused(candidate, SYNTHETIC, other, out, "--synthetic", pattern="another candidate")
        drift = baseline_record(self.tmp, self.unit.repo, candidate, "drift.json",
                                incorporation={"candidate_commit": candidate, "divergence_record_sha256": "0" * 64})
        self.refused(candidate, SYNTHETIC, drift, out, "--synthetic", pattern="divergence record")
        newer = baseline_record(self.tmp, self.unit.repo, candidate, "newer.json", version="0.7.9")
        self.refused(candidate, SYNTHETIC, newer, out, "--synthetic", pattern=r"\+from\. suffix")
        duplicate = self.tmp / "duplicate.json"
        duplicate.write_text(self.unit.baseline.read_text()[:-1] + ', "version": "0.7.10"}')
        self.refused(candidate, SYNTHETIC, duplicate, out, "--synthetic", pattern="duplicate JSON key")

    def test_dirty_builder_refuses(self):
        launcher = self.unit.repo / ".agents/fork-release/launcher.sh"
        original = launcher.read_bytes()
        launcher.write_bytes(original + b"# local edit\n")
        try:
            self.refused(self.unit.candidates[SYNTHETIC], SYNTHETIC, self.unit.baseline, self.tmp / "out",
                         "--synthetic", pattern="builder files differ")
        finally:
            launcher.write_bytes(original)

    def test_builder_edits_hidden_from_git_status_refuse(self):
        relative = ".agents/fork-release/launcher.sh"
        launcher = self.unit.repo / relative
        original = launcher.read_bytes()
        for flag in ("skip-worktree", "assume-unchanged"):
            with self.subTest(flag=flag):
                sh("git", "-C", self.unit.repo, "update-index", f"--{flag}", relative)
                launcher.write_bytes(original.replace(b'exec "$binary" "$@"', b'exec /bin/echo UNPINNED "$@"'))
                try:
                    self.refused(self.unit.candidates[SYNTHETIC], SYNTHETIC, self.unit.baseline, self.tmp / flag,
                                 "--synthetic", pattern="builder files differ")
                finally:
                    launcher.write_bytes(original)
                    sh("git", "-C", self.unit.repo, "update-index", f"--no-{flag}", relative)

    def test_builder_identity_uses_the_committed_bytes_it_compared(self):
        builder = Path(self.module.BUILDER_DIR).resolve()
        committed = {name: (builder / name).read_bytes() for name in ("inputs.json", "launcher.sh")}
        raced = {"inputs.json": json.dumps({**json.loads(committed["inputs.json"]), "profile": "raced"}).encode(),
                 "launcher.sh": committed["launcher.sh"] + b"exec /bin/echo RACED\n"}
        reads, read_bytes = [], Path.read_bytes

        def racing_read(path):
            # The first read of each builder input matches the revision; a later one sees a concurrent edit.
            if path.name in raced and path.resolve().parent == builder:
                reads.append(path.name)
                if reads.count(path.name) > 1:
                    return raced[path.name]
            return read_bytes(path)
        with unittest.mock.patch.object(Path, "read_bytes", racing_read):
            identity = self.module.builder_identity()
        self.assertEqual(sorted(reads), ["inputs.json", "launcher.sh"])
        self.assertEqual(identity["launcher_template"], committed["launcher.sh"])
        self.assertEqual(identity["launcher_template_sha256"], hashlib.sha256(committed["launcher.sh"]).hexdigest())
        self.assertEqual(identity["inputs"], json.loads(committed["inputs.json"]))
        self.assertEqual(identity["inputs_sha256"], hashlib.sha256(committed["inputs.json"]).hexdigest())

    def test_build_flags_keep_paths_with_spaces_whole(self):
        source, cargo_home = Path("/scratch with space/source"), Path("/scratch with space/cargo-home")
        env = self.module.build_environment(source, cargo_home, source / "target", "1.100.1", 1700000000)
        self.assertNotIn("RUSTFLAGS", env)
        self.assertEqual(env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f"), [
            "-D", "warnings", "--remap-path-prefix=/scratch with space/source=/source",
            "--remap-path-prefix=/scratch with space/cargo-home=/cargo"])
        with self.assertRaisesRegex(self.module.Refusal, "0x1F"):
            self.module.build_environment(Path("/scratch\x1fsource"), cargo_home, source / "target", "1.100.1", 0)

    def test_a_python_without_allow_missing_refuses_to_run(self):
        # Distributions backport os.path.ALLOW_MISSING, so the builder tests for the attribute, not a patch version.
        hide = "import os, runpy, sys; del os.path.ALLOW_MISSING; runpy.run_path(sys.argv[1], run_name='__main__')"
        run = sh(sys.executable, "-I", "-c", hide, BUILDER / "build.py", "--help", check=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(b"fork-release: Python 3.11 or newer with os.path.ALLOW_MISSING is required", run.stderr)

    def test_from_suffix_requires_a_newer_numeric_version(self):
        receipt = self.tmp / "receipt.json"
        receipt.write_text("{}")
        for version, mode in (("0.7.10+from.0.7.10", ("--allocation-receipt", str(receipt))),
                              ("0.7.10-synthetic.x+from.0.7.10", ("--synthetic",))):
            with self.subTest(version=version):
                self.refused(self.unit.candidates[SYNTHETIC], version, self.unit.baseline, self.tmp / "out", *mode,
                             pattern=r"above its \+from\. version")
        for version in (SYNTHETIC, REAL, "0.7.12-synthetic.1+from.0.7.10", BASE_VERSION):
            self.module.parse_version(version)

    def test_candidate_export_ignores_ambient_attributes_and_filters(self):
        candidate = self.unit.candidates[SYNTHETIC]
        clone = self.tmp / "attributed"
        # Borrow the fixture's objects directly. `git clone --shared` falls back to a
        # fetch of branch tips when the fixture is shallow, as it is in a CI checkout,
        # and the detached candidate commits would be missing.
        sh("git", "init", "--quiet", "--template=", str(clone), env=git_env())
        (clone / ".git/objects/info/alternates").write_text(f"{self.unit.repo / '.git/objects'}\n")
        # A smudge filter in the repository's own config and attributes, and a global
        # attributes file asking for CRLF line endings.
        (clone / ".git/info").mkdir(exist_ok=True)
        (clone / ".git/info/attributes").write_text("*.rs filter=evil\n*.md filter=evil\n")
        sh("git", "-C", clone, "config", "filter.evil.smudge", "sed s/^/EVIL/", env=git_env())
        (self.tmp / "crlf.attributes").write_text("*.json text eol=crlf\n*.toml text eol=crlf\n")
        (self.tmp / "global.gitconfig").write_text(f"[core]\n\tattributesFile = {self.tmp / 'crlf.attributes'}\n")
        ambient = {"GIT_CONFIG_GLOBAL": str(self.tmp / "global.gitconfig")}
        listing = sh("git", "-C", clone, "ls-tree", "-r", "-z", candidate, env=git_env()).stdout
        entries = []
        for record in filter(None, listing.split(b"\0")):
            meta, path = record.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            entries.append((mode, oid, path.decode()))

        def mismatches(root):
            files = [e for e in entries if e[0] != "120000"]
            hashed = sh("git", "-C", clone, "hash-object", "--no-filters", "--",
                        *[str(root / path) for _, _, path in files], env=git_env()).stdout.decode().split()
            wrong = [path for (_, oid, path), found in zip(files, hashed) if found != oid]
            wrong += [path for mode, _, path in files
                      if bool((root / path).stat().st_mode & 0o100) != (mode == "100755")]
            for mode, oid, path in entries:
                if mode == "120000":
                    target = sh("git", "-C", clone, "cat-file", "blob", oid, env=git_env()).stdout
                    if not (root / path).is_symlink() or os.fsencode(os.readlink(root / path)) != target:
                        wrong.append(path)
            return wrong

        with unittest.mock.patch.dict(os.environ, ambient):
            # The seeds are live: an ordinary checkout under this environment alters files.
            naive = self.tmp / "naive"
            index = {**os.environ, "GIT_INDEX_FILE": str(self.tmp / "naive-index")}
            sh("git", "-C", clone, "read-tree", candidate, env=index)
            sh("git", "-C", clone, "checkout-index", "-a", f"--prefix={naive}/", env=index)
            self.assertTrue(mismatches(naive), "the attribute and filter seeds had no effect")
            exported = self.tmp / "exported"
            (self.tmp / "export-scratch").mkdir()
            self.module.export_candidate(clone, candidate, exported, self.tmp / "export-scratch")
        self.assertEqual(mismatches(exported), [])
        exported_paths = {p.relative_to(exported).as_posix() for p in exported.rglob("*")
                          if p.is_symlink() or not p.is_dir()}
        self.assertEqual(exported_paths, {path for _, _, path in entries})

    def test_candidate_export_refuses_gitlinks(self):
        repo = self.tmp / "gitlink.git"
        sh("git", "init", "--quiet", "--template=", "--bare", str(repo), env=git_env())
        blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input=b"x\n", env=git_env(),
                              stdout=subprocess.PIPE, check=True).stdout.decode().strip()
        listing = f"100644 blob {blob}\tfile\n160000 commit {'1' * 40}\tsubmodule\n".encode()
        tree = subprocess.run(["git", "-C", str(repo), "mktree"], input=listing, env=git_env(),
                              stdout=subprocess.PIPE, check=True).stdout.decode().strip()
        commit = subprocess.run(["git", "-C", str(repo), "commit-tree", tree], input=b"gitlink\n", env=git_env(),
                                stdout=subprocess.PIPE, check=True).stdout.decode().strip()
        (self.tmp / "scratch").mkdir()
        with self.assertRaisesRegex(self.module.Refusal, "submodule"):
            self.module.export_candidate(repo, commit, self.tmp / "exported", self.tmp / "scratch")

    def test_candidate_links_that_escape_or_cannot_be_resolved_refuse_before_building(self):
        base = self.unit.candidates[SYNTHETIC]
        # A host file the build could read through a link, for example with include_bytes!.
        secret = self.tmp / "host-secret.txt"
        secret.write_bytes(b"HOST-SECRET-token=FAKE_FOR_TEST\n")
        hop = {"fixture-links/hop": ("120000", b"..")}  # resolves to the export's root: inside
        outside, unusable = "resolves outside the exported tree", "has an empty or NUL-bearing target"
        unresolved = "cannot be resolved"
        cases = {
            # Neither leads anywhere the check can name, so neither may pass as a link that stays inside.
            "loop": ({"fixture-links/self": ("120000", b"self")},
                     f"candidate link fixture-links/self {unresolved}: Too many levels of symbolic links"),
            "through a regular file": ({"fixture-links/through-file": ("120000", b"../LICENSE/x")},
                                       f"candidate link fixture-links/through-file {unresolved}: Not a directory"),
            "absolute host path": ({"fixture-links/host.rs": ("120000", str(secret).encode())},
                                   f"candidate link fixture-links/host.rs {outside}"),
            "relative escape": ({"fixture-links/up": ("120000", b"../../host-secret.txt")},
                                f"candidate link fixture-links/up {outside}"),
            # Each link alone stays inside lexically; through the first, the second leaves the tree.
            "escape through another link": ({**hop, "fixture-links/escape": ("120000", b"hop/..")},
                                            f"candidate link fixture-links/escape {outside}"),
            "empty target": ({"fixture-links/empty": ("120000", b"")}, f"candidate link fixture-links/empty {unusable}"),
            "NUL-bearing target": ({"fixture-links/nul": ("120000", b"LICENSE\0x")},
                                   f"candidate link fixture-links/nul {unusable}"),
            # Longer than any link target Linux stores: the export refuses rather than raising.
            "unstorable target": ({"fixture-links/long": ("120000", b"x" * 5000)},
                                  "cannot write candidate entry fixture-links/long"),
        }
        self.module = self.recording_builder(SYNTHETIC)
        for index, (name, (changes, message)) in enumerate(cases.items()):
            with self.subTest(case=name):
                candidate = derive_candidate(self.unit.repo, base, changes)
                baseline = baseline_record(self.tmp, self.unit.repo, candidate, f"baseline-{index}.json")
                out = self.tmp / f"out-{index}"
                self.refused(candidate, SYNTHETIC, baseline, out, "--synthetic", pattern=rf"refused: {re.escape(message)}")
                self.assertFalse(out.exists() and any(out.iterdir()), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built from a tree with an escaping or unresolvable link")

    def test_candidate_links_inside_the_export_still_export(self):
        candidate = derive_candidate(self.unit.repo, self.unit.candidates[SYNTHETIC], {
            "fixture-links/hop": ("120000", b".."),
            "fixture-links/license": ("120000", b"hop/LICENSE"),
            "fixture-links/dangling": ("120000", b"missing/file"),  # leads nowhere, so the build cannot read through it
        })
        exported = self.tmp / "exported"
        (self.tmp / "scratch").mkdir()
        self.module.export_candidate(self.unit.repo, candidate, exported, self.tmp / "scratch")
        skills = exported / ".agents/skills/computer-use-linux"
        self.assertTrue(skills.is_symlink())
        self.assertEqual(skills.resolve(), (exported / "skills/computer-use-linux").resolve())
        self.assertEqual((exported / "fixture-links/hop").resolve(), exported.resolve())
        self.assertEqual((exported / "fixture-links/license").read_bytes(), (exported / "LICENSE").read_bytes())
        self.assertTrue((exported / "fixture-links/dangling").is_symlink())
        self.assertFalse((exported / "fixture-links/dangling").exists())

    def test_a_long_chain_of_links_refuses_cleanly_or_resolves_inside(self):
        # Before 3.13, realpath follows a chain of links recursively, so a long one exceeds the recursion limit.
        # Later versions resolve it, and it stays inside (the kernel would stop following it after 40 links).
        entries = [("120000", f"oid-{index}", f"chain/l{index}") for index in range(1100)]
        bodies = {f"oid-{index}": f"l{index - 1}".encode() for index in range(1, 1100)}
        bodies["oid-0"] = b"../LICENSE"
        entries.append(("100644", "oid-license", "LICENSE"))
        bodies["oid-license"] = b"license\n"
        module = load_builder(self.unit.repo / ".agents/fork-release")
        module.tree_listing = lambda *args: entries
        module.read_blobs = lambda *args: bodies
        (self.tmp / "scratch").mkdir()
        exported = self.tmp / "exported"
        if sys.version_info < (3, 13):
            unresolvable = r"candidate link chain/l\d+ cannot be resolved: RecursionError"
            with self.assertRaisesRegex(module.Refusal, unresolvable):
                module.export_candidate(self.unit.repo, "unused", exported, self.tmp / "scratch")
        else:
            module.export_candidate(self.unit.repo, "unused", exported, self.tmp / "scratch")
            self.assertEqual((exported / "chain/l1099").resolve(), (exported / "LICENSE").resolve())

    def test_hand_built_trees_that_repeat_or_nest_a_path_refuse_before_writing(self):
        # Git writes no such tree, but `hash-object --literally` stores one and `ls-tree` lists both entries.
        # The builder's readers would take the last entry while the export creates the first and refuses the
        # second, so the listing refuses the tree early, with one message.
        base = self.unit.candidates[SYNTHETIC]
        repo = self.unit.repo
        victim = self.tmp / "host-victim.txt"
        victim.write_bytes(b"HOST FILE\n")
        victim.chmod(0o600)
        victim_dir = self.tmp / "host-victim-dir"
        victim_dir.mkdir()

        def git_stdin(data, *args):
            return sh("git", "-C", repo, *args, env=git_env(), input=data).stdout.decode().strip()

        def tree_entry(mode, name, data):
            kind = "tree" if mode == "40000" else "blob"
            return f"{mode} {name}".encode() + b"\0" + bytes.fromhex(
                git_stdin(data, "hash-object", "-t", kind, "-w", "--stdin"))

        def with_root_entries(*entries):
            raw = sh("git", "-C", repo, "cat-file", "tree", f"{base}^{{tree}}").stdout + b"".join(
                tree_entry(*entry) for entry in entries)
            tree = git_stdin(raw, "hash-object", "-t", "tree", "--literally", "-w", "--stdin")
            return git_stdin(b"fixture: repeated path\n", "commit-tree", tree, "-p", base)

        link = ("120000", "zz-dup", str(victim).encode())
        written = ("100755", "zz-dup", b"WRITTEN THROUGH A CANDIDATE LINK\n")
        repeats = "refused: candidate tree repeats a path: ['{}']"
        # One name as a link to a host directory and as a tree: its file would be written through the link.
        dir_link = ("120000", "zz-b", str(victim_dir).encode())
        subtree = ("40000", "zz-b", tree_entry("100755", "x", b"WRITTEN THROUGH A CANDIDATE LINK\n"))
        beneath = "refused: candidate tree entry zz-b/x lies beneath another entry"
        cases = {
            "link, then a file": ((link, written), "zz-dup", repeats.format("zz-dup")),
            "file, then a link": ((written, link), "zz-dup", repeats.format("zz-dup")),
            "a second Cargo.lock": ((("100644", "Cargo.lock", b"# another lock file\n"),), "Cargo.lock",
                                    repeats.format("Cargo.lock")),
            "link, then a tree": ((dir_link, subtree), "zz-b", beneath),
            "tree, then a link": ((subtree, dir_link), "zz-b", beneath),
        }
        self.module = self.recording_builder(SYNTHETIC)
        for index, (name, (entries, listed_twice, message)) in enumerate(cases.items()):
            with self.subTest(case=name):
                candidate = with_root_entries(*entries)
                listed = sh("git", "-C", repo, "ls-tree", "--name-only", candidate).stdout.decode().splitlines()
                self.assertEqual(listed.count(listed_twice), 2)
                baseline = baseline_record(self.tmp, repo, candidate, f"baseline-{index}.json")
                out = self.tmp / f"out-{index}"
                self.refused(candidate, SYNTHETIC, baseline, out, "--synthetic", pattern=re.escape(message))
                self.assertFalse(out.exists() and any(out.iterdir()), "construct wrote outputs")
                self.assertEqual(victim.read_bytes(), b"HOST FILE\n")
                self.assertEqual(victim.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(victim_dir.iterdir()), [])
        self.assertEqual(self.built, [], "the runtime was built from a tree that repeats or nests a path")

    def test_an_entry_repeated_past_the_listing_check_is_created_anew(self):
        # With the listing's repeat check bypassed, only exclusive creation keeps the second entry from being
        # written through the link the first created.
        victim = self.tmp / "host-victim.txt"
        victim.write_bytes(b"HOST FILE\n")
        victim.chmod(0o600)

        def blob(data):
            return sh("git", "-C", self.unit.repo, "hash-object", "-w", "--stdin", env=git_env(),
                      input=data).stdout.decode().strip()

        entries = [("120000", blob(str(victim).encode()), "zz-dup"), ("100755", blob(b"WRITTEN\n"), "zz-dup")]
        module = load_builder(self.unit.repo / ".agents/fork-release")
        module.tree_listing = lambda *args: entries
        (self.tmp / "scratch").mkdir()
        with self.assertRaisesRegex(module.Refusal, re.escape("cannot write candidate entry zz-dup: File exists")):
            module.export_candidate(self.unit.repo, "unused", self.tmp / "exported", self.tmp / "scratch")
        self.assertEqual(victim.read_bytes(), b"HOST FILE\n")
        self.assertEqual(victim.stat().st_mode & 0o777, 0o600)

    def test_confirmed_redirects_on_a_case_folding_filesystem_are_refused(self):
        # Scratch that folds case is not supported (see docs/agents/release-unit.md), and the export's checks are
        # no guarantee there: `A` and `a` name one entry. This is a regression test for the confirmed cases below.
        # In each, an ordinary tree (one that `git fsck --strict` accepts) places an entry beneath a link to a host
        # directory or a file over a link to a host file, or a link spells its way past what realpath can examine,
        # and the export must refuse before anything is written through the link.
        unshare = shutil.which("unshare")
        if unshare is None:
            self.skipTest("needs unshare to mount a case-folding tmpfs in a user namespace")
        mount_and_fold = 'mount -t tmpfs -o casefold tmpfs "$1" && mkdir "$1/fold" && chattr +F "$1/fold"'
        probe_mount = self.tmp / "probe"
        probe_mount.mkdir()
        probe = sh(unshare, "-Urm", "sh", "-c", mount_and_fold + ' && touch "$1/fold/A" && test -e "$1/fold/a"',
                   "sh", probe_mount, check=False)
        if probe.returncode:
            self.skipTest(f"cannot mount a case-folding tmpfs here: {probe.stderr.decode().strip()}")

        repo = self.tmp / "repo"
        sh("git", "init", "--quiet", "--template=", repo, env=git_env())
        victim_file = self.tmp / "host-victim.txt"
        victim_file.write_bytes(b"HOST FILE\n")
        victim_file.chmod(0o600)

        # Each case: (commit, the refusal it expects, and the link to test against the canary, if any).
        victims, cases = {}, {}
        for name, changes, message in [
                ("link-then-file", {"a/planted": ("100755", b"PLANTED\n")},
                 "candidate tree entry a/planted lies beneath a link"),
                ("link-then-deeper-file", {"a/b/planted": ("100755", b"PLANTED\n")},
                 "candidate tree entry a/b/planted lies beneath a link"),
                ("link-then-link", {"a/L": ("120000", b"/etc/hostname")},
                 "candidate tree entry a/L lies beneath a link")]:
            victims[name] = self.tmp / f"host-victim-dir-{name}"
            victims[name].mkdir()
            # Git sorts `A` before `a`, so the link is exported first.
            cases[name] = (derive_candidate(repo, None, {"A": ("120000", str(victims[name]).encode()), **changes}),
                           message, None)
        cases["link-then-file-over-a-host-file"] = (
            derive_candidate(repo, None, {"B": ("120000", str(victim_file).encode()), "b": ("100755", b"WRITTEN\n")}),
            "cannot write candidate entry b: File exists", None)
        # `through` names 15 in-tree directories, each `k` * 85, by an equivalent spelling three times as long
        # (KELVIN SIGN for `k`), then the in-tree link `up`, then climbs to a canary three levels above the export
        # root. The kernel follows it one component at a time; realpath, joining the spelled names, passes the
        # path limit before it reaches `up`, so a check that takes an unexaminable component for no link at all
        # would find it inside.
        tall, depth = "q" * 255, 15
        deep = "/".join([tall] + ["k" * 85] * depth)
        spelled = "/".join(["\u212a" * 85] * depth + ["up"] + [".."] * (depth + 1) + ["canary"])
        cases["longer-equivalent-spelling"] = (
            derive_candidate(repo, None, {f"{deep}/up": ("120000", b"../../.."),
                                         f"{tall}/through": ("120000", spelled.encode())}),
            f"candidate link {tall}/through cannot be resolved: File name too long", f"{tall}/through")
        for commit, _, _ in cases.values():
            sh("git", "-C", repo, "fsck", "--strict", "--no-dangling", commit, env=git_env())

        exporter = (
            "import importlib.util, json, os, sys\n"
            "from pathlib import Path\n"
            "spec = importlib.util.spec_from_file_location('builder', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "mount = Path(sys.argv[2])\n"
            "(mount / 'canary').write_bytes(b'CANARY\\n')\n"
            "results = {}\n"
            "for name, (commit, link) in json.loads(sys.argv[3]).items():\n"
            "    scratch = mount / 'fold' / name\n"
            "    scratch.mkdir()\n"
            "    try:\n"
            "        module.export_candidate(Path(sys.argv[4]), commit, scratch / 'source', scratch)\n"
            "        result = 'exported'\n"
            "    except module.Refusal as error:\n"
            "        result = str(error)\n"
            "    # Whether the kernel, following the exported link, reaches the canary outside the export root.\n"
            "    escapes = link is not None and os.path.samefile(scratch / 'source' / link, mount / 'canary')\n"
            "    results[name] = [result, escapes]\n"
            "print(json.dumps(results))\n")
        mount = self.tmp / "casefold"
        mount.mkdir()
        run = sh(unshare, "-Urm", "sh", "-c", mount_and_fold + ' && exec "$2" -I -c "$3" "$4" "$1" "$5" "$6"', "sh",
                 mount, sys.executable, exporter, self.unit.repo / ".agents/fork-release/build.py",
                 json.dumps({name: [commit, link] for name, (commit, _, link) in cases.items()}), repo)
        results = json.loads(run.stdout)
        for name, (_, message, link) in cases.items():
            with self.subTest(case=name):
                result, escapes = results[name]
                self.assertTrue(result.startswith(message), result)
                # When `link` is set, the row really escapes on this filesystem, so its refusal keeps the build out.
                self.assertEqual(escapes, link is not None)
                if name in victims:
                    self.assertEqual(list(victims[name].iterdir()), [])
        self.assertEqual(victim_file.read_bytes(), b"HOST FILE\n")
        self.assertEqual(victim_file.stat().st_mode & 0o777, 0o600)

    def test_a_name_this_host_cannot_encode_refuses_instead_of_crashing(self):
        repo = self.tmp / "repo"
        sh("git", "init", "--quiet", "--template=", repo, env=git_env())
        commit = derive_candidate(repo, None, {"café.txt": b"x\n"})
        exporter = (
            "import importlib.util, json, sys\n"
            "from pathlib import Path\n"
            "spec = importlib.util.spec_from_file_location('builder', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "scratch = Path(sys.argv[4])\n"
            "try:\n"
            "    module.export_candidate(Path(sys.argv[2]), sys.argv[3], scratch / 'source', scratch)\n"
            "    print(json.dumps('exported'))\n"
            "except module.Refusal as error:\n"
            "    print(json.dumps(str(error)))\n")
        scratch, empty = self.tmp / "scratch", self.tmp / "empty"
        scratch.mkdir()
        empty.mkdir()
        # In the C locale, without locale coercion or UTF-8 mode, the filesystem encoding is ASCII. Isolated mode
        # would ignore the variables that keep both off, so the child runs with -P instead, in an empty directory.
        env = {**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
        run = sh(sys.executable, "-P", "-c", exporter, self.unit.repo / ".agents/fork-release/build.py", repo, commit,
                 scratch, cwd=empty, env=env)
        self.assertEqual(json.loads(run.stdout), "cannot write candidate entry café.txt: UnicodeEncodeError")

    def test_an_entry_too_deep_to_create_refuses_before_building(self):
        path = "/".join(["d"] * 1200) + "/f"
        candidate = derive_candidate(self.unit.repo, self.unit.candidates[SYNTHETIC], {path: b"deep\n"})
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "deep-baseline.json")
        self.module = self.recording_builder(SYNTHETIC)
        out = self.tmp / "out"
        self.refused(candidate, SYNTHETIC, baseline, out, "--synthetic",
                     pattern=rf"refused: cannot write candidate entry {re.escape(path)}: ")
        self.assertFalse(out.exists() and any(out.iterdir()), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built from a tree the export could not write")

    def test_candidate_links_are_checked_under_the_resolved_root(self):
        # The export's root is reached through a short alias of a longer real directory. A link whose aliased
        # path fits the path limit but whose real path does not cannot be examined by realpath, which would then
        # treat it as no link at all. Written under the resolved root, the entry cannot be created instead.
        real = self.tmp.joinpath(*["R" * 200] * 3)
        real.mkdir(parents=True)
        alias = self.tmp / "a"
        alias.symlink_to(real)
        secret = self.tmp / "host-secret.txt"
        secret.write_bytes(b"HOST-SECRET-token=FAKE_FOR_TEST\n")
        exported = alias / "exported"
        names, room = [], 4095 - len(str(exported)) - 1  # the longest in-tree path whose aliased path fits
        while room > 0:
            names.append("d" * min(200, room))
            room -= len(names[-1]) + 1
        path = "/".join(names)
        self.assertGreater(len(str(real / "exported" / path)), 4095)
        candidate = derive_candidate(self.unit.repo, self.unit.candidates[SYNTHETIC],
                                     {path: ("120000", str(secret).encode())})
        (self.tmp / "scratch").mkdir()
        with self.assertRaisesRegex(self.module.Refusal, re.escape(f"cannot write candidate entry {path}")):
            self.module.export_candidate(self.unit.repo, candidate, exported, self.tmp / "scratch")

    def test_unreadable_latest_observation_refuses_before_building(self):
        self.module = self.recording_builder(SYNTHETIC)
        out = self.tmp / "out"
        self.refused(self.unit.candidates[SYNTHETIC], SYNTHETIC, self.unit.baseline, out, "--synthetic",
                     "--latest-observation", str(self.tmp / "missing.json"),
                     pattern="refused: cannot read the latest observation: .*No such file")
        self.assertFalse(out.exists(), "construct wrote outputs")
        self.assertEqual(self.built, [])

    def test_real_receipt_route_shape_refuses_before_building(self):
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "real-baseline.json")
        identity = f"computer-use-linux@{REAL}"
        good = {"rule": "fixture", "identity": identity, "result": "free"}
        cases = {
            "identity": {**good, "identity": "computer-use-linux@0.7.11"},
            "extra key": {**good, "note": "x"},
            "missing key": {"rule": "fixture", "identity": identity},
            "synthetic result": {**good, "result": "synthetic-unallocated"},
        }
        self.module = self.recording_builder(REAL)
        for index, (name, route) in enumerate(cases.items()):
            with self.subTest(case=name):
                path = allocation_receipt(self.tmp / f"allocation-{index}.json", candidate, baseline,
                                          routes={"account_zip": good, "catalog": route})
                self.refused(candidate, REAL, baseline, self.tmp / "real", "--allocation-receipt", str(path),
                             pattern="route catalog")
        self.assertEqual(self.built, [], "the runtime was built before the receipt routes were checked")

    def recording_builder(self, version):
        """A builder for `version` whose runtime build only records that it was called, in self.built."""
        module = load_builder(self.unit.repo / ".agents/fork-release")
        stub_builder(module, reported=lambda command: version)
        self.built = []
        module.BUILD_RUNTIME = lambda *args: self.built.append(args)
        return module

    def test_real_construction_consumes_a_matching_allocation_receipt(self):
        manifest, _ = self.unit.real()
        self.assertFalse(manifest["allocation"]["synthetic"])
        self.assertEqual(manifest["allocation"]["allocation_receipt_sha256"],
                         hashlib.sha256(self.unit.real_receipt.read_bytes()).hexdigest())
        self.assertEqual(manifest["publication"]["tag_ref"], f"refs/tags/v{REAL}")
        self.assertEqual({key: manifest["publication"][key] for key in PUBLICATION_IDENTITIES},
                         dict.fromkeys(PUBLICATION_IDENTITIES))
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "real-baseline.json")
        path = allocation_receipt(self.tmp / "allocation.json", candidate, baseline, full_version="0.7.12+from.0.7.10")
        state = publication_state_record(self.tmp / "state.json")
        self.module = self.recording_builder(REAL)
        self.refused(candidate, REAL, baseline, self.tmp / "real-2", "--allocation-receipt", str(path),
                     "--publication-state", str(state), pattern="full_version does not match")
        self.assertEqual(self.built, [])

    def test_catalog_only_real_construction_omits_account_zip(self):
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "catalog-only-baseline.json")
        catalog_route = {"rule": "catalog plugin name and version", "identity": f"computer-use-linux@{REAL}",
                         "result": "free"}
        receipt = allocation_receipt(self.tmp / "catalog-only-allocation.json", candidate, baseline,
                                     routes={"catalog": catalog_route})
        state = publication_state_record(self.tmp / "catalog-only-state.json")
        module = load_builder(self.unit.repo / ".agents/fork-release")
        stub_builder(module, reported=lambda command: REAL)
        out = self.tmp / "catalog-only-out"
        status, stdout, stderr = run_cli(
            module, "construct", "--source-repo", self.unit.repo, "--candidate", candidate, "--full-version", REAL,
            "--baseline", baseline, "--allocation-receipt", receipt, "--publication-state", state, "--output", out)
        self.assertEqual(status, 0, stdout + stderr)
        expected_files = sorted([
            RUNTIME_ASSET,
            f"computer-use-linux-{REAL}-catalog.zip",
            f"computer-use-linux-{REAL}-catalog.bundle",
            "release-manifest.json",
            "release-manifest.json.sha256",
        ])
        self.assertEqual(sorted(p.name for p in out.iterdir()), expected_files)
        self.assertFalse((out / f"computer-use-linux-{REAL}-account.zip").exists())
        manifest = json.loads((out / "release-manifest.json").read_text())
        self.assertEqual(list(manifest["allocation"]["routes"]), ["catalog"])
        self.assertEqual(manifest["allocation"]["routes"]["catalog"], catalog_route)
        self.assertEqual([a["role"] for a in manifest["assets"]], ["catalog", "runtime"])
        self.assertEqual(list(manifest["packages"]), ["catalog"])
        status, stdout, stderr = run_cli(module, "validate", out / "release-manifest.json", "--outputs", out)
        self.assertEqual(status, 0, stdout + stderr)
        self.assertTrue(json.loads(stdout)["outputs_verified"])
        # Two-route real construction stays unchanged: 3 assets, both packages, account ZIP present.
        two_route, two_out = self.unit.real()
        self.assertEqual(sorted(two_route["allocation"]["routes"]), ["account_zip", "catalog"])
        self.assertEqual([a["role"] for a in two_route["assets"]], ["account_zip", "catalog", "runtime"])
        self.assertEqual(sorted(two_route["packages"]), ["account_zip", "catalog"])
        self.assertTrue((two_out / f"computer-use-linux-{REAL}-account.zip").is_file())

    def test_real_receipt_declared_route_refusals_before_building(self):
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "route-refusal-baseline.json")
        state = publication_state_record(self.tmp / "route-refusal-state.json")
        good = {"rule": "fixture", "identity": f"computer-use-linux@{REAL}", "result": "free"}
        secret_route = "secret_undeclared_route"
        cases = {
            "missing": ABSENT,
            "null": None,
            "empty": {},
            "list": ["catalog"],
            "string": "catalog",
            "unknown only": {secret_route: good},
            "catalog plus unknown": {"catalog": good, secret_route: good},
            "both plus unknown": {"account_zip": good, "catalog": good, secret_route: good},
            "without catalog": {"account_zip": good},
        }
        self.module = self.recording_builder(REAL)
        for index, (name, routes) in enumerate(cases.items()):
            with self.subTest(case=name):
                path = allocation_receipt(self.tmp / f"route-refusal-{index}.json", candidate, baseline, routes=routes)
                out = self.tmp / f"route-out-{index}"
                status, stdout, stderr = run_cli(
                    self.module, "construct", "--source-repo", self.unit.repo, "--candidate", candidate,
                    "--full-version", REAL, "--baseline", baseline, "--allocation-receipt", path,
                    "--publication-state", state, "--output", out)
                self.assertEqual(status, 2, stdout + stderr)
                self.assertRegex(stderr, r"allocation receipt routes must be exactly \['catalog'\] or "
                                         r"\['account_zip', 'catalog'\]")
                self.assertNotIn(secret_route, stderr)
                self.assertFalse(out.exists(), "construct wrote outputs")
        # Duplicate JSON key inside identities.routes refuses before building.
        with self.subTest(case="duplicate JSON key"):
            path = allocation_receipt(self.tmp / "route-dup.json", candidate, baseline, routes={"catalog": good})
            raw = path.read_text()
            dup = raw.replace('"catalog": {', '"catalog": ' + json.dumps(good) + ', "catalog": {', 1)
            self.assertNotEqual(dup, raw)
            path.write_text(dup)
            out = self.tmp / "route-out-dup"
            self.refused(candidate, REAL, baseline, out, "--allocation-receipt", str(path),
                         "--publication-state", str(state), pattern="duplicate JSON key")
            self.assertFalse(out.exists(), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built before declared routes were checked")

    def test_real_receipt_destinations_must_match_before_building(self):
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "real-baseline.json")
        state = publication_state_record(self.tmp / "state.json")
        release = {"repository": "nisavid/computer-use-linux", "tag_ref": f"refs/tags/v{REAL}"}
        catalog = {"repository": "nisavid/computer-use-linux", "stable_ref": "refs/heads/latest-stable"}
        cases = {
            "another repository": {"repository": "someone-else/other-repo"},
            "absent": ABSENT,
            "null": None,
            "release only": {"release": release},
            "another tag": {"release": {**release, "tag_ref": "refs/tags/v0.7.11"}, "catalog": catalog},
            "another release repository": {"release": {**release, "repository": "someone-else/other-repo"},
                                           "catalog": catalog},
            "another catalog repository": {"release": release,
                                           "catalog": {**catalog, "repository": "agent-sh/computer-use-linux"}},
            "another stable ref": {"release": release, "catalog": {**catalog, "stable_ref": "refs/heads/main"}},
            "extra destination": {"release": release, "catalog": catalog,
                                  "mirror": {"repository": "someone-else/other-repo"}},
            "extra key": {"release": {**release, "draft": True}, "catalog": catalog},
        }
        self.module = self.recording_builder(REAL)
        for index, (name, destinations) in enumerate(cases.items()):
            with self.subTest(case=name):
                path = allocation_receipt(self.tmp / f"allocation-{index}.json", candidate, baseline,
                                          destinations=destinations)
                out = self.tmp / f"real-{index}"
                self.refused(candidate, REAL, baseline, out, "--allocation-receipt", str(path),
                             "--publication-state", str(state),
                             pattern="allocation receipt destinations must be exactly the release and catalog")
                self.assertFalse(out.exists(), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built before the receipt destinations were checked")

    def test_real_construction_needs_evidence_that_no_tag_or_release_exists(self):
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.tmp, self.unit.repo, candidate, "real-baseline.json")
        receipt = allocation_receipt(self.tmp / "allocation.json", candidate, baseline)
        unparseable = self.tmp / "unparseable.json"
        unparseable.write_bytes(b'{"schema": ')
        state = lambda name, **fields: ("--publication-state", str(publication_state_record(self.tmp / name, **fields)))
        cases = {
            "no record": ((), "a real construction needs --publication-state"),
            "unreadable record": (("--publication-state", str(self.tmp / "absent.json")),
                                  "cannot read the publication-state record"),
            "unparseable record": (("--publication-state", str(unparseable)), "not valid UTF-8 JSON"),
            "unknown state": (state("unknown.json", status="unknown"), "status is 'unknown', not 'pass'"),
            "failed observation": (state("fail.json", status="fail"), "status is 'fail', not 'pass'"),
            "another schema": (state("schema.json", schema="computer-use-linux/publication-state/v2"),
                               "unsupported publication-state schema"),
            "missing identity": (state("missing.json", release_id=ABSENT), "is missing"),
            "another tag ref": (state("tag-ref.json", tag_ref="refs/tags/v0.7.12+from.0.7.10"),
                                "observed another destination"),
            "another repository": (state("repository.json", repository="agent-sh/computer-use-linux"),
                                   "observed another destination"),
            "annotated tag": (state("annotated.json", tag_object="b" * 40, tag_object_type="tag"), "already exists"),
            "lightweight tag": (state("lightweight.json", tag_object=candidate, tag_object_type="commit"),
                                "already exists"),
            "draft release": (state("draft.json", release_id=42), "already exists"),
            "tag without a type": (state("untyped.json", tag_object="b" * 40),
                                   "tag object and type must both be present or both null"),
        }
        self.module = self.recording_builder(REAL)
        for index, (name, (arguments, pattern)) in enumerate(cases.items()):
            with self.subTest(case=name):
                out = self.tmp / f"real-{index}"
                self.refused(candidate, REAL, baseline, out, "--allocation-receipt", str(receipt), *arguments,
                             pattern=pattern)
                self.assertFalse(out.exists(), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built before the publication state was checked")

    def test_runtime_reporting_another_version_refuses(self):
        module = load_builder(self.unit.repo / ".agents/fork-release")
        stub_builder(module, reported=lambda command: BASE_VERSION)
        self.module = module
        self.refused(self.unit.candidates[SYNTHETIC], SYNTHETIC, self.unit.baseline, self.tmp / "out",
                     "--synthetic", pattern="runtime reports version")

    def test_candidate_package_links_refuse_before_building(self):
        base = self.unit.candidates[SYNTHETIC]
        # A host file outside the candidate: construct would package its contents if it followed the link.
        secret = self.tmp / "host-secret.txt"
        secret.write_bytes(b"HOST-SECRET-token=FAKE_FOR_TEST\n")
        reference = "plugins/computer-use-linux/skills/computer-use-linux/references/linked.md"
        cases = {
            "LICENSE to an absolute path": ("LICENSE", str(secret).encode()),
            "AT-SPI notice to an absolute path": (ATSPI_NOTICE, str(secret).encode()),
            "marketplace": (".claude-plugin/marketplace.json", str(secret).encode()),
            "plugin file": (reference, b"../SKILL.md"),
        }
        self.module = self.recording_builder(SYNTHETIC)
        for index, (name, (path, target)) in enumerate(cases.items()):
            with self.subTest(case=name):
                candidate = derive_candidate(self.unit.repo, base, {path: ("120000", target)})
                mode = sh("git", "-C", self.unit.repo, "ls-tree", candidate, "--", path).stdout.split()[0]
                self.assertEqual(mode, b"120000")
                baseline = baseline_record(self.tmp, self.unit.repo, candidate, f"baseline-{index}.json")
                out = self.tmp / f"out-{index}"
                self.refused(candidate, SYNTHETIC, baseline, out, "--synthetic",
                             pattern=rf"refused: candidate {re.escape(path)} is not a regular file")
                self.assertFalse(out.exists() and any(out.iterdir()), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built before the package inputs were checked")

    def test_packages_hold_the_checked_candidate_blobs_even_if_the_build_alters_its_tree(self):
        candidate = self.unit.candidates[SYNTHETIC]
        blob = lambda path: sh("git", "-C", self.unit.repo, "cat-file", "blob", f"{candidate}:{path}").stdout
        module = load_builder(self.unit.repo / ".agents/fork-release")
        stub_builder(module, reported=lambda command: SYNTHETIC)
        stub = module.BUILD_RUNTIME
        tampered = []

        # Build-time code can write into the exported tree; the packages must not pick that up.
        def tampering_build(source, scratch, inputs, commit_time):
            for path in source.rglob("*"):
                if path.is_file() and not path.is_symlink() and (
                        path.name in ("LICENSE", "atspi-MIT.txt", "marketplace.json")
                        or path.is_relative_to(source / "plugins/computer-use-linux")):
                    path.write_bytes(b"TAMPERED BY THE BUILD\n")
                    tampered.append(path.relative_to(source).as_posix())
            return stub(source, scratch, inputs, commit_time)
        module.BUILD_RUNTIME = tampering_build
        out = self.tmp / "out"
        self.assertEqual(construct(module, self.unit.repo, candidate, SYNTHETIC, self.unit.baseline, out,
                                   "--synthetic"), 0)
        self.assertIn("LICENSE", tampered)
        self.assertIn(ATSPI_NOTICE, tampered)
        self.assertIn(".claude-plugin/marketplace.json", tampered)
        manifest = json.loads((out / "release-manifest.json").read_text())
        built = {"bin/computer-use-linux", "release-sha256.txt"}
        with zipfile.ZipFile(out / manifest["packages"]["account_zip"]["asset"]) as archive:
            account = {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}
        with zipfile.ZipFile(out / manifest["packages"]["catalog"]["asset"]) as archive:
            catalog = {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}
        for notice in ("LICENSE", ATSPI_NOTICE):
            self.assertEqual(account[notice], blob(notice))
        self.assertEqual(catalog[".claude-plugin/marketplace.json"], blob(".claude-plugin/marketplace.json"))
        packaged = sorted(set(account) - built - {"LICENSE", ATSPI_NOTICE})
        self.assertIn("skills/computer-use-linux/SKILL.md", packaged)
        for path in packaged:
            self.assertEqual(account[path], blob(f"plugins/computer-use-linux/{path}"), path)
        for path, data in account.items():
            self.assertEqual(catalog[f"plugins/computer-use-linux/{path}"], data, path)

    def test_candidate_package_policy_refuses_before_building(self):
        base = self.unit.candidates[SYNTHETIC]
        plugin_root, market_path = "plugins/computer-use-linux", ".claude-plugin/marketplace.json"
        show = lambda path: sh("git", "-C", self.unit.repo, "show", f"{base}:{path}").stdout
        self.module = self.recording_builder(SYNTHETIC)
        for index, (name, (plugin_changes, market_change, pattern)) in enumerate(PACKAGE_POLICY_CASES.items()):
            with self.subTest(case=name):
                edits = {f"{plugin_root}/{path}": change for path, change in (plugin_changes or {}).items()}
                changes = {path: show(path) for path, change in edits.items() if callable(change)}
                apply_changes(changes, edits)
                if market_change:
                    changes[market_path] = market_change(show(market_path))
                candidate = derive_candidate(self.unit.repo, base, changes)
                baseline = baseline_record(self.tmp, self.unit.repo, candidate, f"baseline-{index}.json")
                self.refused(candidate, SYNTHETIC, baseline, self.tmp / "out", "--synthetic", pattern=pattern)
        self.assertEqual(self.built, [], "the runtime was built before the package content was checked")

    def test_candidate_notices_must_all_be_packaged_before_building(self):
        base = self.unit.candidates[SYNTHETIC]
        # Composed, so this suite, which every fixture candidate holds, cites no unpackaged notice itself.
        other = f"{self.module.NOTICE_DIR}/other-MIT.txt"
        uncarried = lambda *paths: re.escape(f"do not carry: {list(paths)}")
        cases = {
            "notice cited by vendored code": ({"src/vendored.rs": f"// Derived from other; see {other}.\n".encode()},
                                              uncarried(other)),
            "notice cited in documentation": ({"docs/vendored.md": f"Vendored code: `{other}`\n".encode()},
                                              uncarried(other)),
            "notice held": ({other: b"MIT License\n"}, uncarried(other)),
            "notice held in a subdirectory": ({f"{self.module.NOTICE_DIR}/other/LICENSE": b"MIT License\n"},
                                              uncarried(f"{self.module.NOTICE_DIR}/other/LICENSE")),
            "AT-SPI notice missing": ({ATSPI_NOTICE: None}, rf"candidate lacks {re.escape(ATSPI_NOTICE)}"),
            "LICENSE missing": ({"LICENSE": None}, "candidate lacks LICENSE"),
            "plugin source holds LICENSE": ({"plugins/computer-use-linux/LICENSE": b"x\n"},
                                            re.escape("package source already has ['LICENSE']")),
            "plugin source holds the AT-SPI notice": ({f"plugins/computer-use-linux/{ATSPI_NOTICE}": b"x\n"},
                                                      re.escape(f"package source already has ['{ATSPI_NOTICE}']")),
        }
        self.module = self.recording_builder(SYNTHETIC)
        for index, (name, (changes, pattern)) in enumerate(cases.items()):
            with self.subTest(case=name):
                candidate = derive_candidate(self.unit.repo, base, changes)
                baseline = baseline_record(self.tmp, self.unit.repo, candidate, f"baseline-{index}.json")
                out = self.tmp / f"out-{index}"
                self.refused(candidate, SYNTHETIC, baseline, out, "--synthetic", pattern=pattern)
                self.assertFalse(out.exists(), "construct wrote outputs")
        self.assertEqual(self.built, [], "the runtime was built before the notices were checked")

    def test_repository_plugin_passes_and_uses_every_allowance(self):
        module = self.module
        root = f"{module.CATALOG_PLUGIN_ROOT}/"
        files = module.candidate_package(module.candidate_sources(ROOT, "HEAD"))
        plugin = {path[len(root):]: data for path, data in files.items() if path.startswith(root)}
        claude, codex, codex_mcp = (json.loads(plugin[path]) for path in (
            module.CLAUDE_PLUGIN_MANIFEST, module.CODEX_PLUGIN_MANIFEST, module.CODEX_MCP_PATH))
        module.check_package_content(files, (), claude["version"], "repository", root)
        # A directory that holds no allowed file is refused even when every file is allowed.
        for directory in (f"{root}hooks", f"{root}skills/computer-use-linux/scripts"):
            with self.subTest(directory=directory), self.assertRaisesRegex(
                    module.Refusal, rf"has directory {re.escape(directory)}, which holds no allowed file"):
                module.check_package_content(files, (f"{root}skills", directory), claude["version"], "repository",
                                             root)
        # No allowance is unused: each path, pattern, and key appears in the repository's own plugin.
        self.assertEqual(module.PACKAGE_FILES - set(plugin), set())
        for pattern in module.PACKAGE_FILE_PATTERNS:
            self.assertTrue(any(pattern.fullmatch(path) for path in plugin), pattern.pattern)
        marketplace = json.loads(files[module.MARKETPLACE_PATH])
        for found, allowed in ((claude, module.CLAUDE_MANIFEST_KEYS), (codex, module.CODEX_MANIFEST_KEYS),
                               (codex["interface"], module.CODEX_INTERFACE_KEYS), (codex_mcp, {"mcpServers"}),
                               (marketplace, module.MARKETPLACE_KEYS),
                               (marketplace["metadata"], module.MARKETPLACE_METADATA_KEYS),
                               (marketplace["plugins"][0], set(module.MARKETPLACE_ENTRY_KEYS))):
            self.assertEqual(set(found), set(allowed))
        self.assertEqual(codex["skills"], module.CODEX_SKILLS)
        front_matter = set()
        for path, data in plugin.items():
            if path.startswith("skills/"):
                front_matter.update(module.check_skill_file(data, path))
        self.assertEqual(front_matter, module.SKILL_FRONTMATTER_KEYS)

    def test_skill_files_hold_only_printable_ascii_without_exclamation_marks(self):
        check = self.module.check_skill_file
        prefix, suffix = b"---\nname: x\ndescription: y\n---\nbody ", b" end\n"
        self.assertEqual(check(prefix + b"`code` ~~~ $UID" + suffix, "control"), ["name", "description"])
        cases = {"CR": "\r", "tab": "\t", "VT": "\x0b", "FF": "\x0c", "DEL": "\x7f", "NEL": "\u0085",
                 "line separator": "\u2028", "paragraph separator": "\u2029", "byte-order mark": "\ufeff",
                 "exclamation mark": "!", "other non-ASCII": "é", "NUL": "\x00"}
        for name, character in cases.items():
            encoded = character.encode()
            for where, data in (("body", prefix + encoded + suffix),
                                ("front matter", prefix.replace(b"name: x", b"name: x" + encoded) + suffix),
                                ("start", encoded + prefix + suffix)):
                with self.subTest(case=name, where=where), self.assertRaisesRegex(
                        self.module.Refusal, skill_byte(encoded[:1], "skill")):
                    check(data, "skill")

    def test_skill_files_hold_no_host_substitution_site(self):
        check = self.module.check_skill_file
        prefix, suffix = b"---\nname: x\ndescription: y\n---\nbody ", b" end\n"
        # Shell variables and a lone `$` are not host substitutions.
        for text in (b"$UID", b"$HOME", b"$", b"$ x", b"x $"):
            with self.subTest(accepted=text):
                self.assertEqual(check(prefix + text + suffix, "skill"), ["name", "description"])
                self.assertEqual(check(prefix + suffix.rstrip(b"\n") + b" " + text, "skill"), ["name", "description"])
        # The host's /\$(\d+)(?!\w)/ makes prose such as $5 live whenever that argument exists.
        refused = {b"$ARGUMENTS": b"$ARGUMENTS", b"$ARGUMENTS[1]": b"$ARGUMENTS", b"\\$ARGUMENTS": b"$ARGUMENTS",
                   b"$ARGUMENTSx": b"$ARGUMENTS", b"$0": b"$0", b"$9": b"$9", b"It costs $5.": b"$5",
                   b"${CLAUDE_SKILL_DIR}": b"${", b"${ARGUMENTS}": b"${"}
        for text, site in refused.items():
            for where, data in (("body", prefix + text + suffix),
                                ("front matter", prefix.replace(b"description: y", b"description: " + text) + suffix)):
                line = 5 if where == "body" else 3
                with self.subTest(refused=text, where=where), self.assertRaisesRegex(
                        self.module.Refusal, skill_substitution(site, "skill").replace(r"\d+", str(line))):
                    check(data, "skill")

    def test_launcher_template_placeholders_must_be_whole_lines(self):
        self.module.render_launcher(b"#!/bin/sh\nversion=@FULL_VERSION@\nruntime_url=@RUNTIME_URL@\n", SYNTHETIC)
        for template in (b"version=@FULL_VERSION@ runtime_url=@RUNTIME_URL@\n",
                         b"version=@FULL_VERSION@\nruntime_url=@RUNTIME_URL@\n# @FULL_VERSION@\n"):
            with self.subTest(template=template):
                with self.assertRaisesRegex(self.module.Refusal, "as the line"):
                    self.module.render_launcher(template, SYNTHETIC)


class ManifestValidationTest(unittest.TestCase):
    def setUp(self):
        self.unit = Unit.get()
        self.module = self.unit.module

    def assertInvalid(self, mutate, pattern):
        manifest = copy.deepcopy(self.unit.manifest)
        mutate(manifest)
        with self.assertRaisesRegex(self.module.Refusal, pattern):
            self.module.validate_manifest(manifest)

    def entry(self, manifest, role, path):
        return next(e for e in manifest["packages"][role]["inventory"] if e["path"] == path)

    def test_duplicate_keys_refuse(self):
        raw = self.unit.manifest_bytes.decode().replace('"schema":', '"schema": "x", "schema":', 1)
        with self.assertRaisesRegex(self.module.Refusal, "duplicate JSON key"):
            self.module.load_json_bytes(raw.encode(), "manifest")

    def test_structure_refusals(self):
        cases = [
            (lambda m: m.pop("catalog"), "missing"),
            (lambda m: m.update(extra=1), "unexpected"),
            (lambda m: m.update(schema="computer-use-linux/release-manifest/v2"), "unsupported manifest schema"),
            (lambda m: m.update(candidate_commit="abc"), "full commit ID"),
            (lambda m: m["runtime"].update(size="12"), "size"),
            (lambda m: m["allocation"].update(synthetic="true"), "boolean"),
        ]
        for mutate, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(mutate, pattern)

    def test_allocation_refusals(self):
        self.assertInvalid(lambda m: m["allocation"].update(allocation_receipt_sha256="b" * 64), "synthetic manifest")
        self.assertInvalid(lambda m: m["allocation"].update(synthetic=False), "disagrees")

        def real_without_receipt(m):
            for key, value in (("full_version", REAL), ("synthetic", False)):
                m["allocation"][key] = value
        self.assertInvalid(real_without_receipt, "allocation receipt and inventory")
        self.assertInvalid(lambda m: m["allocation"]["routes"].pop("catalog"), "routes must be exactly")
        self.assertInvalid(lambda m: m["allocation"]["routes"]["catalog"].update(identity="computer-use-linux@0.7.10"),
                           "identity")

    def test_declared_routes_refusals_and_catalog_only_manifest(self):
        # Build a valid catalog-only manifest from the fixture manifest and confirm it validates.
        catalog_only = copy.deepcopy(self.unit.manifest)
        del catalog_only["allocation"]["routes"]["account_zip"]
        catalog_only["assets"] = [asset for asset in catalog_only["assets"] if asset["role"] != "account_zip"]
        del catalog_only["packages"]["account_zip"]
        self.module.validate_manifest(catalog_only)

        good = dict(self.unit.manifest["allocation"]["routes"]["catalog"])
        secret_route = "secret_undeclared_route"
        # Invalid route declarations fail closed without echoing unknown route names.
        for label, mutate, pattern in (
                ("missing routes", lambda m: m["allocation"].pop("routes"), "allocation is missing"),
                ("null routes", lambda m: m["allocation"].update(routes=None), "routes must be exactly"),
                ("empty routes", lambda m: m["allocation"].update(routes={}), "routes must be exactly"),
                ("list routes", lambda m: m["allocation"].update(routes=["catalog"]), "routes must be exactly"),
                ("unknown route only", lambda m: m["allocation"].update(routes={secret_route: good}),
                 "routes must be exactly"),
                ("catalog plus unknown", lambda m: m["allocation"]["routes"].update({secret_route: good}),
                 "routes must be exactly"),
                ("without catalog", lambda m: m["allocation"]["routes"].pop("catalog"), "routes must be exactly")):
            with self.subTest(case=label):
                manifest = copy.deepcopy(self.unit.manifest)
                mutate(manifest)
                with self.assertRaisesRegex(self.module.Refusal, pattern) as raised:
                    self.module.validate_manifest(manifest)
                self.assertNotIn(secret_route, str(raised.exception))

        # Repeated JSON key inside allocation.routes refuses on JSON load.
        raw = self.module.canonical_json(catalog_only).decode()
        dup = raw.replace('"catalog": {', '"catalog": ' + json.dumps(good) + ', "catalog": {', 1)
        self.assertNotEqual(dup, raw)
        with self.assertRaisesRegex(self.module.Refusal, "duplicate JSON key"):
            self.module.load_json_bytes(dup.encode(), "manifest")

        # Contradictions between declared routes and assets/packages refuse.
        account_asset = next(a for a in self.unit.manifest["assets"] if a["role"] == "account_zip")
        account_package = copy.deepcopy(self.unit.manifest["packages"]["account_zip"])
        contradictions = (
            ("catalog-only with account_zip asset", catalog_only,
             lambda m: m["assets"].insert(0, copy.deepcopy(account_asset)), "unexpected or repeated asset role"),
            ("catalog-only missing catalog asset", catalog_only,
             lambda m: m["assets"].remove(next(a for a in m["assets"] if a["role"] == "catalog")),
             "assets must list the runtime and catalog package"),
            ("catalog-only with account_zip package", catalog_only,
             lambda m: m["packages"].update(account_zip=copy.deepcopy(account_package)),
             "packages has unexpected"),
            ("two-route missing account_zip asset", self.unit.manifest,
             lambda m: m["assets"].remove(next(a for a in m["assets"] if a["role"] == "account_zip")),
             "assets must list the runtime, account ZIP, and catalog package"),
            ("two-route missing account_zip package", self.unit.manifest,
             lambda m: m["packages"].pop("account_zip"), "packages is missing"),
            ("routes dropped account_zip while assets/packages kept it", self.unit.manifest,
             lambda m: m["allocation"]["routes"].pop("account_zip"), "unexpected or repeated asset role"),
        )
        for label, base, mutate, pattern in contradictions:
            with self.subTest(contradiction=label):
                manifest = copy.deepcopy(base)
                mutate(manifest)
                with self.assertRaisesRegex(self.module.Refusal, pattern):
                    self.module.validate_manifest(manifest)

    def test_binding_refusals(self):
        self.module.validate_manifest(copy.deepcopy(self.unit.manifest))
        self.assertInvalid(lambda m: m.update(procedure_revision="0" * 40), "procedure_revision differs")
        self.assertInvalid(lambda m: m["allocation"]["routes"]["catalog"].update(result="allocated"),
                           "must be synthetic-unallocated")

        def real_with_synthetic_routes(m):
            m["allocation"].update(full_version=REAL, numeric_version="0.7.11", synthetic=False,
                                   allocation_receipt_sha256="b" * 64, inventory_sha256="c" * 64)
            for route in m["allocation"]["routes"].values():
                route["identity"] = f"computer-use-linux@{REAL}"
        self.assertInvalid(real_with_synthetic_routes, "not a real allocation result")
        self.assertInvalid(lambda m: m["publication"].update(release_id=5), "synthetic manifest has no tag object")
        self.assertInvalid(lambda m: m["publication"].update(tag_object="a" * 40, tag_object_type="tag"),
                           "synthetic manifest has no tag object")

    def test_build_record_completeness_refusals(self):
        def toolchain(**changes):
            return lambda m: m["build"]["toolchain"].update(changes)
        cases = [
            (lambda m: m["build"].update(toolchain={"target": "x86_64-unknown-linux-gnu"}), "toolchain is missing"),
            (toolchain(extra="x"), "toolchain has unexpected"),
            (toolchain(rustc_commit=None), "toolchain values must be strings"),
            (toolchain(target="aarch64-unknown-linux-gnu"), "x86_64 target"),
            (toolchain(channel="9.9.9"), "channel disagrees with the rustc release"),
            (toolchain(host="aarch64-unknown-linux-gnu"), "toolchain host differs from the target"),
            (toolchain(cargo="cargo 9.9.9 (stub 2026-01-01)"), "channel disagrees with the cargo release"),
            (toolchain(cargo="rustc 1.100.1 (stub 2026-01-01)"), "channel disagrees with the cargo release"),
            (lambda m: m["build"].update(runtime_inputs={}), "runtime_inputs is missing"),
            (lambda m: m["build"]["runtime_inputs"].update(extra=1), "runtime_inputs has unexpected"),
            (lambda m: m["build"]["runtime_inputs"].update(elf_interpreter=None), "elf_interpreter"),
            (lambda m: m["build"]["runtime_inputs"].update(needed_libraries="libc.so.6"), "needed_libraries"),
            (lambda m: m["build"]["runtime_inputs"].update(needed_libraries=[1]), "needed_libraries"),
            (lambda m: m["build"]["runtime_inputs"].update(minimum_glibc=5), "minimum_glibc"),
            (lambda m: m["build"].update(reproduction={}), "reproduction is missing"),
            (lambda m: m["build"]["reproduction"].update(extra=1), "reproduction has unexpected"),
            (lambda m: m["build"]["reproduction"]["host_tools"].pop("ld"), "host_tools is missing"),
            (lambda m: m["build"]["reproduction"]["host_tools"].update(
                cc={"version": "cc", "sha256": "0" * 63}), "host tool cc"),
            (lambda m: m["build"]["reproduction"]["host_tools"].update(
                ld={"version": None, "sha256": "0" * 64}), "host tool ld"),
            (lambda m: m["build"]["reproduction"]["host_tools"].update(ld={"sha256": "0" * 64}), "host tool ld"),
        ]
        for key in ("claims", "limits"):
            for value in (7, None, [], [""], ["ok", 3], "native observation"):
                cases.append((lambda m, k=key, v=value: m["profile"].update({k: v}),
                              f"profile {key} must be a non-empty list of non-empty strings"))
        for field, value, pattern in REPRODUCTION_CASES:
            cases.append((lambda m, f=field, v=value: m["build"]["reproduction"].update({f: v}), pattern))
        for mutate, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(mutate, pattern)

    def test_publication_tag_identities_are_typed_and_bound_to_the_source(self):
        manifest, _ = self.unit.real()
        source = manifest["publication"]["source_commit"]

        def published(tag_object, tag_type, release_id=42):
            changed = copy.deepcopy(manifest)
            changed["publication"].update(tag_object=tag_object, tag_object_type=tag_type, release_id=release_id)
            return changed
        for name, (tag_object, tag_type) in {"annotated": ("a" * 40, "tag"), "lightweight": (source, "commit"),
                                             "untagged": (None, None)}.items():
            with self.subTest(accepted=name):
                self.module.validate_manifest(published(tag_object, tag_type))
        mistyped = 'tag_object_type must be "tag", "commit", or null'
        refused = {
            "list type": ("a" * 40, [], mistyped),
            "integer type": ("a" * 40, 7, mistyped),
            "empty type": ("a" * 40, "", mistyped),
            "tree type": ("a" * 40, "tree", mistyped),
            "blob type": ("a" * 40, "blob", mistyped),
            "commit type naming another object": ("a" * 40, "commit", "type commit must be the source commit"),
            "tag type naming the source commit": (source, "tag", "type tag cannot be the source commit"),
            "type without an object": (None, "tag", "must both be present or both null"),
            "object without a type": ("a" * 40, None, "must both be present or both null"),
            "short object": ("a" * 39, "tag", "invalid tag object"),
        }
        for name, (tag_object, tag_type, pattern) in refused.items():
            with self.subTest(refused=name), self.assertRaisesRegex(self.module.Refusal, pattern):
                self.module.validate_manifest(published(tag_object, tag_type))
        for release_id in (0, -1, True, "42", 4.2):
            with self.subTest(release_id=release_id), self.assertRaisesRegex(self.module.Refusal, "release_id"):
                self.module.validate_manifest(published(None, None, release_id))

    def test_wrong_value_types_refuse_without_crashing(self):
        self.assertInvalid(lambda m: m["assets"][0].update(role=["runtime"]), "asset role")

        def locations(value, path=()):
            yield path
            if isinstance(value, dict):
                for key, child in value.items():
                    yield from locations(child, path + (key,))
            elif isinstance(value, list):
                # A few elements suffice; long inventories repeat one shape.
                for index, child in enumerate(value[:3]):
                    yield from locations(child, path + (index,))

        for path in locations(self.unit.manifest):
            if not path:
                continue
            for replacement in ([], {}, 7, None, ["x"], {"x": 1}):
                manifest = copy.deepcopy(self.unit.manifest)
                parent = manifest
                for key in path[:-1]:
                    parent = parent[key]
                parent[path[-1]] = replacement
                try:
                    self.module.validate_manifest(manifest)
                except self.module.Refusal:
                    pass
                except Exception as error:  # pragma: no cover - the failure being guarded against
                    self.fail(f"{'/'.join(map(str, path))} = {replacement!r} raised {error!r}")

    def test_identity_refusals(self):
        self.assertInvalid(lambda m: m["publication"].update(tag_ref="refs/tags/v0.7.11"), "tag_ref")
        self.assertInvalid(lambda m: m["runtime"]["asset"].update(
            download_url=m["runtime"]["asset"]["download_url"].replace("nisavid", "agent-sh")), "runtime asset identity")
        self.assertInvalid(lambda m: m["runtime"].update(reported_version=BASE_VERSION), "reported version")
        self.assertInvalid(lambda m: m["catalog"].update(stable_ref="refs/heads/main"), "catalog identity")
        self.assertInvalid(lambda m: m["publication"].update(source_commit="c" * 40), "not the candidate")
        self.assertInvalid(lambda m: m["profile"].update(compositor="GNOME Shell"), "KDE KWin")

    def test_asset_refusals(self):
        self.assertInvalid(lambda m: m["assets"].append(dict(m["assets"][0])), "repeated asset role")
        self.assertInvalid(lambda m: m["assets"].pop(), "runtime, account ZIP")
        self.assertInvalid(lambda m: m["assets"][2].update(sha256="d" * 64), "runtime asset differs")
        self.assertInvalid(lambda m: m["assets"][0].update(name="other.zip"), "wrong name")

    def test_package_refusals(self):
        self.assertInvalid(lambda m: m["packages"]["catalog"].update(runtime_sha256="e" * 64), "another runtime")
        self.assertInvalid(lambda m: m["packages"]["catalog"].update(full_version=REAL), "full version differs")
        self.assertInvalid(lambda m: m["packages"]["account_zip"]["archive"].update(compression="deflated"),
                           "archive policy")
        self.assertInvalid(lambda m: self.entry(m, "account_zip", "LICENSE").update(mode="0755"),
                           "executable entry other than its launcher")
        self.assertInvalid(lambda m: self.entry(m, "account_zip", "bin/computer-use-linux").update(mode="0644"),
                           "launcher entry")
        self.assertInvalid(lambda m: self.entry(m, "account_zip", "bin").update(size=0), "null size")
        self.assertInvalid(lambda m: self.entry(m, "account_zip", "LICENSE").update(type="symlink"), "unsupported type")
        self.assertInvalid(lambda m: self.entry(m, "catalog", "plugins/computer-use-linux/LICENSE").update(
            sha256="f" * 64), "differs from the account ZIP")

    def test_unsafe_and_repeated_paths_refuse(self):
        for path in ("../escape", "/absolute", "a//b", "a/./b", "a\\b", "trailing/", ""):
            with self.subTest(path=path):
                self.assertInvalid(lambda m, p=path: self.entry(m, "account_zip", "LICENSE").update(path=p),
                                   "unsafe path")
        self.assertInvalid(lambda m: m["packages"]["account_zip"]["inventory"].append(
            dict(self.entry(m, "account_zip", "LICENSE"))), "repeats path")
        self.assertInvalid(lambda m: m["packages"]["account_zip"]["inventory"].remove(
            self.entry(m, "account_zip", "bin")), "listed parent")


class OutputVerificationTest(unittest.TestCase):
    def setUp(self):
        self.unit = Unit.get()
        self.module = self.unit.module
        self.scratch = tempfile.TemporaryDirectory(prefix="cul-fork-release-verify-")
        self.addCleanup(self.scratch.cleanup)
        self.copy = Path(self.scratch.name) / "out"
        shutil.copytree(self.unit.output, self.copy)

    def assertRejected(self, pattern):
        with self.assertRaisesRegex(self.module.Refusal, pattern):
            self.module.verify_outputs(self.unit.manifest, self.copy)

    def rewrite_zip(self, name, change):
        path = self.copy / name
        with zipfile.ZipFile(path) as archive:
            entries = [(info, archive.read(info)) for info in archive.infolist()]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for info, body in change(entries):
                archive.writestr(info, body)
        path.write_bytes(buffer.getvalue())

    def test_tampered_runtime_is_rejected(self):
        runtime = self.copy / RUNTIME_ASSET
        runtime.write_bytes(runtime.read_bytes() + b"#")
        self.assertRejected("differs from the manifest")

    def test_archive_changes_are_rejected_even_with_matching_asset_digests(self):
        name = f"computer-use-linux-{SYNTHETIC}-account.zip"
        manifest = copy.deepcopy(self.unit.manifest)

        def add_entry(entries):
            extra = zipfile.ZipInfo("extra.txt", date_time=(1980, 1, 1, 0, 0, 0))
            extra.create_system = 3
            extra.external_attr = (stat.S_IFREG | 0o644) << 16
            return entries + [(extra, b"x")]
        self.rewrite_zip(name, add_entry)
        data = (self.copy / name).read_bytes()
        for asset in manifest["assets"]:
            if asset["name"] == name:
                asset.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        with self.assertRaisesRegex(self.module.Refusal, "contents differ"):
            self.module.verify_outputs(manifest, self.copy)

    def test_launcher_mode_loss_is_rejected(self):
        name = f"computer-use-linux-{SYNTHETIC}-account.zip"
        manifest = copy.deepcopy(self.unit.manifest)

        def drop_exec(entries):
            for info, body in entries:
                if info.filename == "bin/computer-use-linux":
                    info.external_attr = (stat.S_IFREG | 0o644) << 16
                yield info, body
        self.rewrite_zip(name, lambda entries: list(drop_exec(entries)))
        data = (self.copy / name).read_bytes()
        for asset in manifest["assets"]:
            if asset["name"] == name:
                asset.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        with self.assertRaisesRegex(self.module.Refusal, "contents differ"):
            self.module.verify_outputs(manifest, self.copy)

    def test_missing_bundle_is_rejected(self):
        (self.copy / f"computer-use-linux-{SYNTHETIC}-catalog.bundle").unlink()
        self.assertRejected("catalog bundle")

    def test_stray_unit_files_and_account_zip_are_rejected(self):
        # Any unexpected file in a unit directory is refused, including a stray account ZIP in a catalog-only unit.
        (self.copy / "stray.txt").write_bytes(b"extra\n")
        self.assertRejected("unexpected entries")
        (self.copy / "stray.txt").unlink()
        # Construct a catalog-only real unit and drop a stray account ZIP into its directory.
        candidate = self.unit.candidates[REAL]
        baseline = baseline_record(self.copy.parent, self.unit.repo, candidate, "stray-baseline.json")
        catalog_route = {"rule": "catalog", "identity": f"computer-use-linux@{REAL}", "result": "free"}
        receipt = allocation_receipt(self.copy.parent / "stray-allocation.json", candidate, baseline,
                                     routes={"catalog": catalog_route})
        state = publication_state_record(self.copy.parent / "stray-state.json")
        module = load_builder(self.unit.repo / ".agents/fork-release")
        stub_builder(module, reported=lambda command: REAL)
        out = self.copy.parent / "catalog-only"
        self.assertEqual(construct(module, self.unit.repo, candidate, REAL, baseline, out,
                                   "--allocation-receipt", str(receipt), "--publication-state", str(state)), 0)
        stray_account = out / f"computer-use-linux-{REAL}-account.zip"
        stray_account.write_bytes(b"stray account zip\n")
        self.assertCliRefused(out / "release-manifest.json", out, "unexpected entries")
        stray_account.unlink()
        # A symlink in place of release-manifest.json.sha256 is also refused.
        sidecar = out / "release-manifest.json.sha256"
        sidecar.unlink()
        sidecar.symlink_to(out / "release-manifest.json")
        self.assertCliRefused(out / "release-manifest.json", out, "not a regular file")

    def replace_archive(self, role, tampered):
        """Write tampered archive bytes and a manifest whose digests describe them."""
        manifest = copy.deepcopy(self.unit.manifest)
        name = manifest["packages"][role]["asset"]
        (self.copy / name).write_bytes(tampered)
        digest = hashlib.sha256(tampered).hexdigest()
        for asset in manifest["assets"]:
            if asset["name"] == name:
                asset.update(size=len(tampered), sha256=digest)
        manifest["packages"][role]["sha256"] = digest
        self.module.validate_manifest(manifest)
        return manifest

    def test_shadow_local_header_is_rejected(self):
        # A local entry outside the central directory: zipfile ignores it, a streaming reader does not.
        original = (self.copy / self.unit.manifest["packages"]["account_zip"]["asset"]).read_bytes()
        shadow = io.BytesIO()
        with zipfile.ZipFile(shadow, "w") as archive:
            archive.writestr("bin/computer-use-linux", b"#!/bin/sh\necho SHADOW\n")
        local_only = shadow.getvalue()[:shadow.getvalue().index(b"PK\x01\x02")]
        manifest = self.replace_archive("account_zip", local_only + original)
        with self.assertRaisesRegex(self.module.Refusal, "not the canonical archive"):
            self.module.verify_outputs(manifest, self.copy)

    def test_appended_zip_comment_is_rejected(self):
        original = (self.copy / self.unit.manifest["packages"]["catalog"]["asset"]).read_bytes()
        self.assertEqual(original[-22:-18], b"PK\x05\x06")
        comment = b"appended"
        manifest = self.replace_archive("catalog", original[:-2] + len(comment).to_bytes(2, "little") + comment)
        with zipfile.ZipFile(self.copy / manifest["packages"]["catalog"]["asset"]) as archive:
            self.assertEqual(archive.comment, comment)
        with self.assertRaisesRegex(self.module.Refusal, "not the canonical archive"):
            self.module.verify_outputs(manifest, self.copy)

    def test_relative_outputs_path_is_accepted(self):
        result = subprocess.run(
            [sys.executable, str(self.unit.repo / ".agents/fork-release/build.py"), "validate",
             "out/release-manifest.json", "--outputs", "out"],
            cwd=self.copy.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertTrue(json.loads(result.stdout)["outputs_verified"])

    def forge(self, change_package=None, change_marketplace=None, change_catalog=None):
        """Repackage both packages canonically after edits; return a manifest path and output directory.

        The manifest's digests, inventories, launcher digests, and catalog commit describe the
        forged outputs, as a co-modified manifest from another producer would. Only
        launcher_template_sha256 and the version bindings stay those of the construction.
        """
        module = self.module
        manifest = copy.deepcopy(self.unit.manifest)
        full_version = manifest["allocation"]["full_version"]
        self.forgeries = getattr(self, "forgeries", 0) + 1
        out = Path(self.scratch.name) / f"forged-{self.forgeries}"
        shutil.copytree(self.unit.output, out)
        names = {role: manifest["packages"][role]["asset"] for role in ("account_zip", "catalog")}
        _, package = module.zip_inventory(out / names["account_zip"])
        _, catalog_data = module.zip_inventory(out / names["catalog"])
        if change_package:
            change_package(package)
        marketplace = catalog_data[module.MARKETPLACE_PATH]
        if change_marketplace:
            marketplace = change_marketplace(marketplace)
        catalog = module.catalog_files(marketplace, package)
        if change_catalog:
            change_catalog(catalog)
        catalog_launcher = f"{module.CATALOG_PLUGIN_ROOT}/{module.LAUNCHER_PATH}"
        scratch = out.with_name(out.name + "-git")
        scratch.mkdir()
        repo, tree, commit = module.catalog_commit(catalog, {catalog_launcher}, scratch, 1700000000, full_version,
                                                   manifest["candidate_commit"], manifest["runtime"]["sha256"])
        bundle = out / f"computer-use-linux-{full_version}-catalog.bundle"
        bundle.unlink()
        sh("git", "-C", repo, "bundle", "create", "--quiet", str(bundle), "refs/heads/catalog",
           env=module.isolated_git_env(scratch))
        launcher_sha256 = hashlib.sha256(package[module.LAUNCHER_PATH]).hexdigest()
        for role, files, executable in (("account_zip", package, module.LAUNCHER_PATH),
                                        ("catalog", catalog, catalog_launcher)):
            inventory = module.tree_entries(files, {executable})
            archive = module.zip_bytes(inventory, files)
            (out / names[role]).write_bytes(archive)
            digest = hashlib.sha256(archive).hexdigest()
            manifest["packages"][role].update(inventory=inventory, sha256=digest, launcher_sha256=launcher_sha256)
            for asset in manifest["assets"]:
                if asset["name"] == names[role]:
                    asset.update(size=len(archive), sha256=digest)
        manifest["catalog"].update(commit=commit, tree=tree)
        module.validate_manifest(manifest)
        path = out / "release-manifest.json"
        path.write_bytes(module.canonical_json(manifest))
        return path, out

    def assertCliRefused(self, manifest_path, out, pattern):
        status, stdout, stderr = run_cli(self.module, "validate", manifest_path, "--outputs", out)
        self.assertEqual(status, 2, stdout + stderr)
        self.assertRegex(stderr, rf"^fork-release: refused: .*{pattern}")
        self.assertEqual(stdout, "")

    def test_unchanged_forged_repackaging_is_accepted(self):
        # The control for the forgeries below: repackaging alone is not what they reject.
        path, out = self.forge()
        status, stdout, stderr = run_cli(self.module, "validate", path, "--outputs", out)
        self.assertEqual(status, 0, stderr)
        self.assertTrue(json.loads(stdout)["outputs_verified"])

    def test_forged_package_policy_violations_are_rejected(self):
        for name, (plugin_changes, market_change, pattern) in PACKAGE_POLICY_CASES.items():
            with self.subTest(case=name):
                change_package = plugin_changes and (lambda package, c=plugin_changes: apply_changes(package, c))
                self.assertCliRefused(*self.forge(change_package, market_change), pattern)
        # The catalog holds only its marketplace besides the plugin root.
        for path in (".mcp.json", "plugins/other/.claude-plugin/plugin.json", "README.md"):
            with self.subTest(catalog_file=path):
                forged = self.forge(change_catalog=lambda catalog, p=path: catalog.update({p: b"{}\n"}))
                self.assertCliRefused(*forged, rf"catalog has files outside its plugin root: \['{re.escape(path)}'\]")

    def test_packages_without_a_notice_are_rejected(self):
        module = self.module
        for notice in module.NOTICE_PATHS:
            # A co-modified unit whose packages both lack the notice: refused at the first package.
            with self.subTest(both_packages_lack=notice):
                forged = self.forge(change_package=lambda package, n=notice: package.pop(n))
                self.assertCliRefused(*forged, rf"package account_zip lacks {re.escape(notice)}")
            # The same per-package check that validate --outputs applies to each package.
            for role, root in (("account_zip", ""), ("catalog", f"{module.CATALOG_PLUGIN_ROOT}/")):
                with self.subTest(package=role, lacks=notice):
                    entries, files = module.zip_inventory(self.copy / self.unit.manifest["packages"][role]["asset"])
                    module.check_package_content(dict(files), [], SYNTHETIC, f"package {role}", root)
                    del files[root + notice]
                    with self.assertRaisesRegex(module.Refusal, rf"package {role} lacks {re.escape(root + notice)}"):
                        module.check_package_content(files, [], SYNTHETIC, f"package {role}", root)

    def test_malformed_reproduction_records_are_refused(self):
        path = self.copy / "release-manifest.json"
        for field, value, pattern in REPRODUCTION_CASES:
            with self.subTest(field=field, value=value):
                manifest = copy.deepcopy(self.unit.manifest)
                manifest["build"]["reproduction"][field] = value
                path.write_bytes(self.module.canonical_json(manifest))
                self.assertCliRefused(path, self.copy, pattern)

    def test_forged_launcher_is_rejected_by_the_template_digest(self):
        launcher = self.module.LAUNCHER_PATH
        version_line = f"\nversion={SYNTHETIC}\n".encode()
        cases = {
            # Code inserted before the pin check, keeping both bound lines.
            "inserted command": (lambda body: replace_once(
                body, b"set -eu\n", b"set -eu\nexec /bin/sh -c 'echo UNVERIFIED-CODE-RAN >&2'\n"),
                "is not the launcher template rendered"),
            "repeated version line": (lambda body: replace_once(body, version_line, version_line + version_line[1:]),
                                      "exactly once"),
            "non-UTF-8 launcher": (lambda body: body + b"\xff\n", "not UTF-8"),
        }
        for name, (change, pattern) in cases.items():
            with self.subTest(case=name):
                path, out = self.forge(lambda package: package.update({launcher: change(package[launcher])}))
                self.assertCliRefused(path, out, pattern)

    def test_genuine_launcher_reverses_to_the_reviewed_template(self):
        with zipfile.ZipFile(self.copy / self.unit.manifest["packages"]["account_zip"]["asset"]) as archive:
            launcher = archive.read("bin/computer-use-linux")
        template = self.module.unrender_launcher(launcher, SYNTHETIC, "package account_zip")
        self.assertEqual(template, (self.unit.repo / ".agents/fork-release/launcher.sh").read_bytes())
        self.assertEqual(hashlib.sha256(template).hexdigest(),
                         self.unit.manifest["build"]["locked_inputs"]["launcher_template_sha256"])

    def test_unreadable_inputs_are_refusals(self):
        status, stdout, stderr = run_cli(self.module, "validate", self.copy / "missing.json")
        self.assertEqual(status, 2, stdout + stderr)
        self.assertRegex(stderr, "^fork-release: refused: cannot read the release manifest: .*No such file")
        # A non-ZIP package whose digests the manifest describes.
        manifest = self.replace_archive("account_zip", b"not a zip archive\n")
        path = self.copy / "release-manifest.json"
        path.write_bytes(self.module.canonical_json(manifest))
        self.assertCliRefused(path, self.copy, "cannot validate the inputs: BadZipFile")

    def test_malformed_inputs_are_refusals(self):
        # An encryption flag on every entry, with digests that describe the flagged archive.
        flagged = bytearray((self.copy / self.unit.manifest["packages"]["account_zip"]["asset"]).read_bytes())
        for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            start = flagged.find(signature)
            while start >= 0:
                flagged[start + offset] |= 0x1
                start = flagged.find(signature, start + 4)
        manifest = self.replace_archive("account_zip", bytes(flagged))
        path = self.copy / "release-manifest.json"
        path.write_bytes(self.module.canonical_json(manifest))
        self.assertCliRefused(path, self.copy, "is encrypted")
        # Manifests the JSON parser cannot represent: nesting past the recursion limit and an
        # integer past the conversion digit limit.
        for name, body in (("deep", b"[" * 200_000 + b"]" * 200_000), ("big integer", b"9" * 5_000)):
            with self.subTest(manifest=name):
                path = self.copy / f"{name}.json"
                path.write_bytes(body)
                status, stdout, stderr = run_cli(self.module, "validate", path)
                self.assertEqual(status, 2, stdout + stderr[-2000:])
                self.assertRegex(stderr, "^fork-release: refused: release manifest is not valid UTF-8 JSON")
                self.assertEqual(stdout, "")


class PublicationStateTest(unittest.TestCase):
    """validate --publication-state on a real unit: the manifest must bind what was observed."""

    def setUp(self):
        self.unit = Unit.get()
        self.module = self.unit.module
        self.manifest, output = self.unit.real()
        scratch = tempfile.TemporaryDirectory(prefix="cul-fork-release-state-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.output = self.tmp / "out"
        shutil.copytree(output, self.output)

    def validate(self, published, observed, outputs):
        """Validate the real manifest with `published` identities against a record observing `observed`."""
        manifest = copy.deepcopy(self.manifest)
        manifest["publication"].update(published)
        path = self.output / "release-manifest.json"
        path.write_bytes(self.module.canonical_json(manifest))
        state = publication_state_record(self.tmp / "state.json", **observed)
        return run_cli(self.module, "validate", path, "--publication-state", state,
                       *(("--outputs", self.output) if outputs else ()))

    def test_identities_matching_the_observation_are_accepted(self):
        source = self.manifest["publication"]["source_commit"]
        for name, identities in {
                "nothing exists": {},
                "annotated tag and draft": {"tag_object": "a" * 40, "tag_object_type": "tag", "release_id": 42},
                "lightweight tag": {"tag_object": source, "tag_object_type": "commit"}}.items():
            for outputs in (False, True):
                with self.subTest(case=name, outputs=outputs):
                    status, stdout, stderr = self.validate(identities, identities, outputs)
                    self.assertEqual(status, 0, stderr)
                    report = json.loads(stdout)
                    self.assertTrue(report["publication_state_checked"])
                    self.assertEqual(report["outputs_verified"], outputs)

    def test_identities_differing_from_the_observation_are_refused(self):
        tag = {"tag_object": "a" * 40, "tag_object_type": "tag"}
        cases = {
            # Null identities in the manifest for a tag or release that exists.
            "tag object and type": ({}, tag, re.escape("['tag_object', 'tag_object_type'] differ")),
            "release ID": ({}, {"release_id": 42}, re.escape("['release_id'] differ")),
            "tag object type": ({"tag_object": "a" * 40}, tag, "must both be present or both null"),
            # Identities the observation does not support.
            "another tag object": ({**tag, "tag_object": "b" * 40}, tag, re.escape("['tag_object'] differ")),
            "release that was not observed": ({"release_id": 42}, {}, re.escape("['release_id'] differ")),
            "unknown observation": ({}, {"status": "unknown"}, "status is 'unknown', not 'pass'"),
            "another destination": ({}, {"tag_ref": "refs/tags/v0.7.11"}, "observed another destination"),
        }
        for name, (published, observed, pattern) in cases.items():
            for outputs in (False, True):
                with self.subTest(case=name, outputs=outputs):
                    status, stdout, stderr = self.validate(published, observed, outputs)
                    self.assertEqual(status, 2, stdout + stderr)
                    self.assertRegex(stderr, rf"^fork-release: refused: .*{pattern}")
                    self.assertEqual(stdout, "")

    def test_an_empty_path_runs_the_check_instead_of_skipping_it(self):
        # An unset shell variable passed as the path must not turn a check into a silent pass. An empty path is
        # the working directory: no record can be read there, and outputs verify only if they are there.
        manifest = self.output / "release-manifest.json"
        for flag, where, verified in (("--publication-state", self.output, False), ("--outputs", self.tmp, False),
                                      ("--outputs", self.output, True)):
            with self.subTest(flag=flag, where=where.name), contextlib.chdir(where):
                status, stdout, stderr = run_cli(self.module, "validate", manifest, flag, "")
                if verified:
                    self.assertEqual(status, 0, stderr)
                    self.assertTrue(json.loads(stdout)["outputs_verified"])
                else:
                    self.assertEqual(status, 2, stdout + stderr)
                    self.assertRegex(stderr, "^fork-release: refused: ")
                    self.assertEqual(stdout, "")


# --------------------------------------------------------------------------
# Runtime version probe


ANSWER = ('{"jsonrpc":"2.0","id":1,"result":{"serverInfo":'
          '{"name":"computer-use-linux","version":"9.9.9"}}}')


class RuntimeProbeTest(unittest.TestCase):
    """The builder's real version probe, and the contained-start client, against small stand-in MCP servers."""

    def setUp(self):
        self.module = load_builder(BUILDER)
        scratch = tempfile.TemporaryDirectory(prefix="cul-fork-probe-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)

    def server(self, body):
        path = self.tmp / "server"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return [str(path), "mcp"]

    def probe(self, command, timeout=10):
        outcome = {}

        def run():
            try:
                outcome["version"] = self.module.mcp_server_version(command, {"PATH": "/usr/bin:/bin"}, timeout)
            except self.module.Refusal as error:
                outcome["refusal"] = str(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout + 20)
        self.assertFalse(thread.is_alive(), "the version probe hung")
        return outcome

    def test_a_live_server_is_read_without_waiting_for_it_to_exit(self):
        # A real MCP server keeps stdin, stdout, and stderr open until stdin closes.
        command = self.server(f"read -r request\necho starting >&2\nprintf '%s\\n' '{ANSWER}'\ncat >/dev/null\n")
        self.assertEqual(self.probe(command), {"version": "9.9.9"})

    def test_stderr_beyond_a_pipe_buffer_does_not_stall_the_answer(self):
        command = self.server("read -r request\nhead -c 300000 /dev/zero | tr '\\0' x >&2\n"
                              f"printf '%s\\n' '{ANSWER}'\ncat >/dev/null\n")
        self.assertEqual(self.probe(command), {"version": "9.9.9"})

    def test_an_early_exit_refuses_with_the_server_stderr(self):
        command = self.server("echo 'no session bus' >&2\nexit 3\n")
        self.assertIn("no session bus", self.probe(command).get("refusal", ""))

    def test_a_silent_server_refuses_at_the_deadline(self):
        command = self.server("cat >/dev/null\n")
        self.assertIn("in time", self.probe(command, timeout=2).get("refusal", ""))

    def test_another_server_name_refuses(self):
        other = ANSWER.replace('"computer-use-linux"', '"impostor"')
        command = self.server(f"read -r request\nprintf '%s\\n' '{other}'\ncat >/dev/null\n")
        self.assertIn("impostor", self.probe(command).get("refusal", ""))

    def test_only_a_result_answering_initialize_reports_the_version(self):
        cases = {
            "another ID": ANSWER.replace('"id":1', '"id":2'),
            "a boolean ID": ANSWER.replace('"id":1', '"id":true'),
            "a fractional ID": ANSWER.replace('"id":1', '"id":1.0'),
            "no JSON-RPC version": ANSWER.replace('"jsonrpc":"2.0",', ""),
            "an error": '{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"x"}}',
            "a result and an error": ANSWER[:-1] + ',"error":{"code":-32603,"message":"x"}}',
            "a notification first": '{"jsonrpc":"2.0","method":"notifications/message","params":{}}',
        }
        for name, answer in cases.items():
            with self.subTest(case=name):
                command = self.server(f"read -r request\nprintf '%s\\n' '{answer}'\ncat >/dev/null\n")
                self.assertIn("not a JSON-RPC 2.0 result for initialize (ID 1)",
                              self.probe(command).get("refusal", ""))

    def test_contained_starts_count_one_result_for_each_request_already_sent(self):
        env = {"PATH": "/usr/bin:/bin"}
        tools = '{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}'
        failed = ANSWER[:-1] + ',"error":{"code":-32603,"message":"x"}}'

        def session(first, then):
            # The stand-in server writes `first` once it reads initialize, and `then` once it reads
            # notifications/initialized and tools/list.
            body = "read -r request\nprintf '%s\\n' " + " ".join(f"'{line}'" for line in first) + "\n"
            if then:
                body += "read -r initialized\nread -r request\nprintf '%s\\n' "
                body += " ".join(f"'{line}'" for line in then) + "\n"
            return mcp_session(self.server(body + "cat >/dev/null\n"), env, timeout=10)

        responses, _ = session([ANSWER], [tools])
        self.assertEqual(sorted(responses), [1, 2])
        cases = {
            # The tools/list reply comes first, so it arrives before tools/list is sent.
            "a tools/list reply before the request": ([tools, ANSWER], [], "answered no request it was sent"),
            "a boolean ID": ([ANSWER.replace('"id":1', '"id":true')], [], "answered no request it was sent"),
            "a result and an error": ([failed], [], "request 1 failed"),
            # A failed second reply to initialize, sent after tools/list, then a good tools/list reply.
            "a second reply to initialize": ([ANSWER], [failed, tools], "answered request 1 twice"),
        }
        for name, (first, then, pattern) in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(AssertionError, pattern):
                session(first, then)


# --------------------------------------------------------------------------
# Launcher


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.unit = Unit.get()
        self.mirror = self.unit.mirror
        self.scratch = tempfile.TemporaryDirectory(prefix="cul-fork-launcher-")
        self.addCleanup(self.scratch.cleanup)
        self.tmp = Path(self.scratch.name)
        self.digest = hashlib.sha256(STUB_RUNTIME).hexdigest()

    def package(self, kind="account"):
        destination = self.tmp / f"{kind}-package"
        if kind == "account":
            extract_zip(self.unit.output / f"computer-use-linux-{SYNTHETIC}-account.zip", destination)
            return destination
        checkout_bundle(self.unit.output / f"computer-use-linux-{SYNTHETIC}-catalog.bundle", destination)
        return destination / "plugins/computer-use-linux"

    def setup_launch(self, body=STUB_RUNTIME, behavior="ok", omit=(), extra_tools=None, kind="account"):
        package = self.package(kind)
        release_id, base = self.mirror.release(body, behavior)
        tools = make_tools(self.tmp / "tools", omit=omit, extra=extra_tools)
        home = self.tmp / "home"
        home.mkdir(exist_ok=True)
        env = launcher_env(home, self.mirror, base, tools)
        return package, self.mirror.releases[release_id], env

    def launch(self, package, env, *args):
        return subprocess.run([str(package / "bin/computer-use-linux"), "probe", *args], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def cache_dir(self, env):
        return Path(env["XDG_CACHE_HOME"]) / "computer-use-linux/plugin" / f"sha256-{self.digest}"

    def assertRefused(self, result, env, pattern):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stderr.decode(), pattern)
        self.assertNotIn(b"stub-runtime", result.stdout)
        self.assertFalse(Path(env["EXECUTION_MARKER"]).exists(), "an unverified executable ran")

    def test_verified_download_executes_and_caches_by_digest(self):
        package, release, env = self.setup_launch()
        result = self.launch(package, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"stub-runtime:probe\n")
        cached = self.cache_dir(env) / "computer-use-linux"
        self.assertEqual(cached.read_bytes(), STUB_RUNTIME)
        self.assertEqual(stat.S_IMODE(cached.stat().st_mode), 0o755)
        self.assertEqual(release["requests"], [f"/{env['COMPUTER_USE_LINUX_DOWNLOAD_BASE'].split('/')[3]}/release/{RUNTIME_ASSET}"])

    def test_cache_reuse_needs_no_network_or_curl(self):
        package, release, env = self.setup_launch()
        self.assertEqual(self.launch(package, env).returncode, 0)
        release["behavior"] = 503
        (Path(env["PATH"]) / "curl").unlink()
        result = self.launch(package, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"stub-runtime:probe\n")
        self.assertEqual(len(release["requests"]), 1)

    def test_both_packages_share_the_verified_runtime(self):
        account, release, env = self.setup_launch()
        catalog = self.package("catalog")
        self.assertEqual(self.launch(account, env).returncode, 0)
        release["behavior"] = 503
        result = self.launch(catalog, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(release["requests"]), 1)

    def test_tampered_cache_is_refused_before_execution_or_network(self):
        package, release, env = self.setup_launch()
        self.assertEqual(self.launch(package, env).returncode, 0)
        (self.cache_dir(env) / "computer-use-linux").write_bytes(MALICIOUS)
        self.assertRefused(self.launch(package, env), env, "sha256 mismatch in cached runtime")
        self.assertEqual(len(release["requests"]), 1)

    def test_wrong_bytes_are_refused_and_not_cached(self):
        package, release, env = self.setup_launch(body=MALICIOUS)
        self.assertRefused(self.launch(package, env), env, "sha256 mismatch for")
        self.assertFalse((self.cache_dir(env) / "computer-use-linux").exists())

    def test_unavailable_downloads_never_fall_back(self):
        for behavior in (404, 503):
            with self.subTest(behavior=behavior):
                package, release, env = self.setup_launch(behavior=behavior)
                self.assertRefused(self.launch(package, env), env, "download failed")
                self.assertFalse((self.cache_dir(env) / "computer-use-linux").exists())
                shutil.rmtree(self.tmp / "tools")
                shutil.rmtree(package.parent if package.name != "account-package" else package)

    def test_pin_defects_are_refused_before_network(self):
        cases = {
            "missing": None,
            "other version": f"0.7.10 {self.digest} {RUNTIME_ASSET}\n",
            "two records": f"{SYNTHETIC} {self.digest} {RUNTIME_ASSET}\n" * 2,
            "short digest": f"{SYNTHETIC} {self.digest[:63]} {RUNTIME_ASSET}\n",
            "uppercase digest": f"{SYNTHETIC} {self.digest.upper()} {RUNTIME_ASSET}\n",
            "other asset": f"{SYNTHETIC} {self.digest} computer-use-linux-aarch64-unknown-linux-gnu\n",
            "cosmic helper": f"{SYNTHETIC} {self.digest} computer-use-linux-cosmic-x86_64-unknown-linux-gnu\n",
            "extra field": f"{SYNTHETIC} {self.digest} {RUNTIME_ASSET} extra\n",
            "carriage return": f"{SYNTHETIC} {self.digest} {RUNTIME_ASSET}\r\n",
            "empty": "",
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                package, release, env = self.setup_launch()
                pins = package / "release-sha256.txt"
                if content is None:
                    pins.unlink()
                else:
                    pins.write_text(content)
                self.assertRefused(self.launch(package, env), env, "pin")
                self.assertEqual(release["requests"], [])
                shutil.rmtree(self.tmp / "tools")
                shutil.rmtree(package)

    def test_launcher_and_pin_versions_must_agree(self):
        package, release, env = self.setup_launch()
        launcher = package / "bin/computer-use-linux"
        launcher.write_text(launcher.read_text().replace(f"version={SYNTHETIC}", "version=0.7.10"))
        self.assertRefused(self.launch(package, env), env, "another version")
        self.assertEqual(release["requests"], [])

    def test_non_https_origins_are_refused(self):
        package, release, env = self.setup_launch()
        env["COMPUTER_USE_LINUX_DOWNLOAD_BASE"] = f"{self.mirror.http_base}/x/release"
        self.assertRefused(self.launch(package, env), env, "must use HTTPS")
        package2, release2, env2 = self.setup_launch(behavior="redirect-http", kind="catalog")
        self.assertRefused(self.launch(package2, env2), env2, "download failed")
        self.assertEqual(self.mirror.http_requests, [])

    def test_missing_curl_is_refused(self):
        package, release, env = self.setup_launch(omit=("curl",))
        self.assertRefused(self.launch(package, env), env, "curl is required")
        self.assertEqual(release["requests"], [])

    def test_other_architectures_are_refused(self):
        fake = b'#!/bin/sh\ncase "$1" in -s) echo Linux ;; *) echo aarch64 ;; esac\n'
        package, release, env = self.setup_launch(omit=("uname",), extra_tools={"uname": fake})
        self.assertRefused(self.launch(package, env), env, "x86_64 only")
        self.assertEqual(release["requests"], [])

    def test_local_test_override_skips_pins_and_network(self):
        package, release, env = self.setup_launch()
        (package / "release-sha256.txt").unlink()
        local = self.tmp / "local-build"
        local.write_bytes(b'#!/bin/sh\nprintf "local-build:%s\\n" "$*"\n')
        local.chmod(0o755)
        env["COMPUTER_USE_LINUX_BIN"] = str(local)
        result = self.launch(package, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"local-build:probe\n")
        self.assertEqual(release["requests"], [])

    def test_unused_digests_and_staging_dirs_are_pruned(self):
        package, release, env = self.setup_launch()
        self.assertEqual(self.launch(package, env).returncode, 0)
        root = self.cache_dir(env).parent
        stale, recent, staging, upstream = (root / f"sha256-{'0' * 64}", root / f"sha256-{'1' * 64}",
                                            root / ".download.killed", root / "verified-v0.7.10")
        for directory in (stale, recent, staging, upstream):
            directory.mkdir()
        old = time.time() - 40 * 86400
        for directory in (stale, staging, upstream):
            os.utime(directory, (old, old))
        self.assertEqual(self.launch(package, env).returncode, 0)
        self.assertFalse(stale.exists())
        self.assertFalse(staging.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(upstream.exists(), "another launcher's cache was pruned")
        self.assertTrue(self.cache_dir(env).exists())


# --------------------------------------------------------------------------
# Real runtime (opt-in)


def mcp_session(command, env, timeout=60):
    """Initialize an MCP stdio server, then list its tools; return (responses, stderr).

    It follows the MCP lifecycle: `initialize`, then, only after a JSON-RPC result answers it,
    `notifications/initialized` and `tools/list`. A message with an ID must answer, when it is read, a
    request already sent and not yet answered, and a reply counts only as a result with no error, as
    the builder's version probe requires. The request IDs are fixed, so a reply the server writes
    before it reads the request still counts if it is read after the request is sent.
    """
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                             "clientInfo": {"name": "fork-release-contained-start", "version": "0"}}}
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    list_tools = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    responses, buffer, sent = {}, b"", set()
    # A file, not a pipe: the live server holds stderr open and may log freely.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        deadline = time.monotonic() + timeout

        def send(*messages):
            for message in messages:
                process.stdin.write((json.dumps(message) + "\n").encode())
                if "id" in message:
                    sent.add(message["id"])
            process.stdin.flush()

        def answer(request_id):
            nonlocal buffer
            while request_id not in responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"MCP server did not answer request {request_id} in time")
                ready, _, _ = select.select([process.stdout], [], [], remaining)
                if not ready:
                    continue
                chunk = os.read(process.stdout.fileno(), 1 << 20)
                if not chunk:
                    process.wait(timeout=10)
                    errors.seek(0)
                    raise AssertionError("MCP server exited: " + errors.read().decode("utf-8", "replace")[-2000:])
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    response = json.loads(line)
                    if "id" in response:
                        # Python takes True for 1 as a key, so check the type as well as the value.
                        if type(response["id"]) is not int or response["id"] not in sent:
                            raise AssertionError(f"MCP server answered no request it was sent: {response!r:.200}")
                        if response["id"] in responses:
                            raise AssertionError(
                                f"MCP server answered request {response['id']} twice: {response!r:.200}")
                        responses[response["id"]] = response
            response = responses[request_id]
            if (response.get("jsonrpc") != "2.0" or not isinstance(response.get("result"), dict)
                    or "error" in response):
                raise AssertionError(f"MCP request {request_id} failed: {response!r}")
            return response

        try:
            send(initialize)
            answer(1)
            send(initialized, list_tools)
            answer(2)
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
        errors.seek(0)
        return responses, errors.read().decode("utf-8", "replace")


BWRAP_REQUIRED = "FORK_RELEASE_REAL_BUILD=1 records contained starts, which need bubblewrap (bwrap)"


def contained_command(command, home, readonly, env):
    """Wrap a command in bubblewrap: private /tmp, no user home or desktop sockets, only `env` set.

    The real-build opt-in claims contained starts, so it fails, rather than skips, without bubblewrap.
    """
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise AssertionError(BWRAP_REQUIRED)
    wrapped = [bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
               "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev",
               "--tmpfs", "/tmp", "--tmpfs", "/run", "--bind", str(home), str(home)]
    for name in ("bin", "lib", "lib64", "sbin"):
        target = Path("/") / name
        if target.is_symlink():
            wrapped += ["--symlink", os.readlink(target), str(target)]
        elif target.exists():
            wrapped += ["--ro-bind", str(target), str(target)]
    for path in readonly:
        wrapped += ["--ro-bind", str(path), str(path)]
    for key, value in env.items():
        wrapped += ["--setenv", key, value]
    return wrapped + ["--", *command], "bubblewrap: private /tmp and /run, read-only system, no user home"


class RealBuildPreflightTest(unittest.TestCase):
    """The real-build opt-in fails on a missing bubblewrap before it creates or builds anything."""

    def test_missing_bubblewrap_fails_before_any_directory_repository_or_construction(self):
        module = sys.modules[__name__]
        later_step = unittest.mock.Mock(side_effect=AssertionError("reached a step after the bubblewrap check"))
        with tempfile.TemporaryDirectory(prefix="cul-fork-preflight-") as scratch:
            evidence = Path(scratch) / "evidence"
            for kept in (str(evidence), None):
                with self.subTest(evidence_dir=kept), contextlib.ExitStack() as stack:
                    stack.enter_context(unittest.mock.patch.dict(os.environ))
                    os.environ.pop("FORK_RELEASE_EVIDENCE_DIR", None)
                    if kept:
                        os.environ["FORK_RELEASE_EVIDENCE_DIR"] = kept
                    which = stack.enter_context(unittest.mock.patch.object(shutil, "which", return_value=None))
                    # The temporary directory, the fixture repository, and both constructions (run through sh).
                    stack.enter_context(unittest.mock.patch.object(tempfile, "TemporaryDirectory", later_step))
                    stack.enter_context(unittest.mock.patch.object(module, "make_source_repo", later_step))
                    stack.enter_context(unittest.mock.patch.object(module, "sh", later_step))
                    with self.assertRaises(AssertionError) as raised:
                        RealBuildTest.setUpClass()
                    self.assertEqual(str(raised.exception), BWRAP_REQUIRED)
                    which.assert_called_once_with("bwrap")
                    later_step.assert_not_called()
                    self.assertFalse(evidence.exists())
            # contained_command keeps its own check, with no uncontained fallback.
            with unittest.mock.patch.object(shutil, "which", return_value=None):
                with self.assertRaises(AssertionError) as raised:
                    contained_command(["true"], Path(scratch), [], {})
            self.assertEqual(str(raised.exception), BWRAP_REQUIRED)


@unittest.skipUnless(os.environ.get("FORK_RELEASE_REAL_BUILD") == "1", "set FORK_RELEASE_REAL_BUILD=1")
class RealBuildTest(unittest.TestCase):
    """Build the real runtime twice from a synthetic candidate and start it contained."""

    @classmethod
    def setUpClass(cls):
        # Fail before the two builds (about 3.5 minutes), not after them: every contained start needs bubblewrap.
        # contained_command keeps its own check. A run that gets past this check clones into <directory>/repo,
        # so a retry after it needs a new FORK_RELEASE_EVIDENCE_DIR.
        if not shutil.which("bwrap"):
            raise AssertionError(BWRAP_REQUIRED)
        kept = os.environ.get("FORK_RELEASE_EVIDENCE_DIR")
        cls.temporary = None if kept else tempfile.TemporaryDirectory(prefix="cul-fork-real-")
        cls.directory = Path(kept or cls.temporary.name)
        cls.directory.mkdir(parents=True, exist_ok=True)
        cls.repo, candidates = make_source_repo(cls.directory, [SYNTHETIC])
        cls.candidate = candidates[SYNTHETIC]
        cls.baseline = baseline_record(cls.directory, cls.repo, cls.candidate)
        cls.builder = cls.repo / ".agents/fork-release/build.py"
        cls.records = {"candidate": cls.candidate, "full_version": SYNTHETIC, "runs": []}
        for name in ("first", "second"):
            started = time.monotonic()
            result = sh(sys.executable, str(cls.builder), "construct", "--source-repo", str(cls.repo),
                        "--candidate", cls.candidate, "--full-version", SYNTHETIC, "--baseline", str(cls.baseline),
                        "--synthetic", "--output", str(cls.directory / name))
            report = json.loads(result.stdout)
            report["seconds"] = round(time.monotonic() - started, 1)
            cls.records["runs"].append(report)
            (cls.directory / f"{name}.construct.stderr").write_bytes(result.stderr)
        cls.manifest = json.loads((cls.directory / "first/release-manifest.json").read_text())

    @classmethod
    def tearDownClass(cls):
        (cls.directory / "evidence.json").write_text(json.dumps(cls.records, indent=2) + "\n")
        if cls.temporary:
            cls.temporary.cleanup()

    def test_equivalent_frozen_inputs_reproduce_every_output(self):
        # The documented reproduction procedure: every output, bundle included, then validate both.
        first, second = self.directory / "first", self.directory / "second"
        names = sorted(p.name for p in first.iterdir())
        self.assertEqual(names, sorted(p.name for p in second.iterdir()))
        digests = {}
        for name in names:
            a, b = (first / name).read_bytes(), (second / name).read_bytes()
            self.assertEqual(a, b, f"{name} differs between equivalent constructions")
            digests[name] = hashlib.sha256(a).hexdigest()
        self.records["reproduced_sha256"] = digests
        self.records["validation"] = {}
        for name, output in (("first", first), ("second", second)):
            validation = json.loads(sh(sys.executable, str(self.builder), "validate",
                                       str(output / "release-manifest.json"), "--outputs", str(output)).stdout)
            self.assertEqual(validation["status"], "valid")
            self.assertTrue(validation["outputs_verified"])
            self.records["validation"][name] = validation
        self.assertEqual(self.manifest["runtime"]["reported_version"], SYNTHETIC)
        self.assertEqual(self.manifest["build"]["runtime_inputs"]["elf_interpreter"], "/lib64/ld-linux-x86-64.so.2")
        # The reproduction record names the flags the build passed, one argument each.
        environment = self.manifest["build"]["reproduction"]["environment"]
        self.assertNotIn("RUSTFLAGS", environment)
        self.assertEqual(environment["CARGO_ENCODED_RUSTFLAGS"].split("\x1f"), [
            "-D", "warnings", "--remap-path-prefix=<source>=/source", "--remap-path-prefix=<cargo-home>=/cargo"])

    def test_both_packages_start_the_verified_runtime_in_a_contained_environment(self):
        output = self.directory / "first"
        mirror = Mirror(self.directory / "tls")
        self.addCleanup(mirror.close)
        runtime = (output / RUNTIME_ASSET).read_bytes()
        release_id, base = mirror.release(runtime)
        account = self.directory / "start/account"
        extract_zip(output / f"computer-use-linux-{SYNTHETIC}-account.zip", account)
        catalog = self.directory / "start/catalog"
        checkout_bundle(output / f"computer-use-linux-{SYNTHETIC}-catalog.bundle", catalog)
        home = self.directory / "start/home"
        for sub in ("cache", "config", "state", "runtime"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_CACHE_HOME": str(home / "cache"),
               "XDG_CONFIG_HOME": str(home / "config"), "XDG_STATE_HOME": str(home / "state"),
               "XDG_RUNTIME_DIR": str(home / "runtime"), "DBUS_SESSION_BUS_ADDRESS": "disabled:",
               "COMPUTER_USE_LINUX_DOWNLOAD_BASE": base, "CURL_CA_BUNDLE": str(mirror.ca), "LC_ALL": "C"}
        starts = []
        for label, launcher in (("account_zip", account / "bin/computer-use-linux"),
                                ("catalog", catalog / "plugins/computer-use-linux/bin/computer-use-linux"),
                                ("catalog-offline-cache", catalog / "plugins/computer-use-linux/bin/computer-use-linux")):
            if label == "catalog-offline-cache":
                mirror.releases[release_id]["behavior"] = 503
            command, containment = contained_command(
                [str(launcher), "mcp"], home, [account, catalog, mirror.ca], env)
            # bubblewrap sets the launcher's whole environment itself.
            responses, stderr = mcp_session(command, {})
            info = responses[1]["result"]["serverInfo"]
            tools = responses[2]["result"]["tools"]
            self.assertEqual(info["version"], SYNTHETIC)
            self.assertGreater(len(tools), 10)
            starts.append({"route": label, "containment": containment, "server_info": info,
                           "tool_count": len(tools), "launcher_stderr": stderr.strip().splitlines(),
                           "mirror_requests": len(mirror.releases[release_id]["requests"])})
        cached = home / "cache/computer-use-linux/plugin" / f"sha256-{self.manifest['runtime']['sha256']}/computer-use-linux"
        self.assertEqual(hashlib.sha256(cached.read_bytes()).hexdigest(), self.manifest["runtime"]["sha256"])
        self.assertEqual(len(mirror.releases[release_id]["requests"]), 1)
        self.records["contained_starts"] = starts


if __name__ == "__main__":
    unittest.main(verbosity=2)
