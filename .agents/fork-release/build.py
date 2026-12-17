#!/usr/bin/env python3
"""Construct and validate a computer-use-linux fork release unit.

`construct` builds the KDE Wayland x86_64 runtime from a frozen candidate
commit, packages the declared installation packages (the immutable catalog, and
the account-importable ZIP when declared in `allocation.routes`), creates the
catalog commit, and writes a computer-use-linux/release-manifest/v1 record.
`validate` checks a manifest, and optionally the constructed outputs, before a
consumer acts on them. docs/agents/release-unit.md defines the interface.
Neither command allocates, tags, uploads, imports, or publishes anything.
"""

import argparse
import hashlib
import io
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

# The export resolves links with os.path.ALLOW_MISSING. Distributions backport it, so test for the attribute,
# not a patch version.
if sys.version_info < (3, 11) or not hasattr(os.path, "ALLOW_MISSING"):
    sys.exit("fork-release: Python 3.11 or newer with os.path.ALLOW_MISSING is required "
             "(3.11.13, 3.12.11, 3.13.4, 3.14, or a distribution backport)")

BUILDER_DIR = Path(__file__).resolve().parent
BUILDER_FILES = ("build.py", "inputs.json", "launcher.sh")
REPOSITORY = "nisavid/computer-use-linux"
MANIFEST_SCHEMA = "computer-use-linux/release-manifest/v1"
BASELINE_SCHEMA = "computer-use-linux/incorporated-baseline/v1"
RECEIPT_SCHEMA = "computer-use-linux/release-receipt/v1"
INPUTS_SCHEMA = "computer-use-linux/fork-release-inputs/v1"
# Builder-defined: what was observed at a version's release destination before construction.
PUBLICATION_STATE_SCHEMA = "computer-use-linux/publication-state/v1"
# The manifest's publication identities that exist only once a tag or release does.
PUBLICATION_IDENTITIES = ("tag_object", "tag_object_type", "release_id")
STABLE_REF = "refs/heads/latest-stable"
RUNTIME_NAME = "computer-use-linux"
RUNTIME_ASSET = "computer-use-linux-x86_64-unknown-linux-gnu"
PLUGIN_NAME = "computer-use-linux"
PLUGIN_SOURCE = "plugins/computer-use-linux"
MARKETPLACE_PATH = ".claude-plugin/marketplace.json"
DIVERGENCE_RECORD_PATH = "docs/agents/fork-stewardship.md"
LAUNCHER_PATH = "bin/computer-use-linux"
# Launcher template lines that construct renders and validate reverses: (prefix, placeholder).
LAUNCHER_BINDINGS = (("version=", "@FULL_VERSION@"), ("runtime_url=", "@RUNTIME_URL@"))
PIN_PATH = "release-sha256.txt"
LICENSE_PATH = "LICENSE"
NOTICE_DIR = "THIRD_PARTY_LICENSES"
# License notices both packages carry at the plugin root, each the candidate's blob at the same path:
# the repository license and the notice of the vendored AT-SPI code that the runtime contains.
NOTICE_PATHS = (LICENSE_PATH, f"{NOTICE_DIR}/atspi-MIT.txt")
# Text cites NOTICE_DIR/<name> when <name> is spelled in ASCII letters, digits, "-", and "_", with dots between
# them; this reads the longest such spelling and does not detect a citation spelled otherwise.
# check_notice_coverage requires every one cited to be packaged.
NOTICE_REFERENCE = re.compile(re.escape(NOTICE_DIR).encode() + rb"/([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)")
CATALOG_PLUGIN_ROOT = "plugins/computer-use-linux"
# The catalog's marketplace entry must route to the plugin root the catalog carries.
MARKETPLACE_SOURCE = f"./{CATALOG_PLUGIN_ROOT}"
# The marketplace's own name, which hosts place in install paths.
MARKETPLACE_NAME = "computer-use-linux"
CLAUDE_PLUGIN_MANIFEST = ".claude-plugin/plugin.json"
CODEX_PLUGIN_MANIFEST = ".codex-plugin/plugin.json"
CODEX_MCP_PATH = "codex-mcp.json"
# Version sources outside the package; check_package_content checks the packaged ones.
VERSION_SOURCES = (("Cargo.toml", "cargo"), ("package.json", "json:version"))
# The packaged MCP servers start the bundled launcher and nothing else.
CLAUDE_MCP_SERVERS = {PLUGIN_NAME: {"command": "${CLAUDE_PLUGIN_ROOT}/" + LAUNCHER_PATH, "args": ["mcp"]}}
CODEX_MCP_REFERENCE = f"./{CODEX_MCP_PATH}"
CODEX_MCP_LAUNCH = {"command": f"./{LAUNCHER_PATH}", "args": ["mcp"], "cwd": "."}
# Closed package-content allowlists, owned by check_package_content. Anything a host could load
# besides these (a root .mcp.json or .lsp.json, hooks/, commands/, agents/, another manifest key,
# a skill hook or shell-command directive) is refused, so a package starts only its bundled launcher.
# Paths are relative to the plugin root: the account ZIP root and the catalog's CATALOG_PLUGIN_ROOT.
SKILL_DIR = "skills/computer-use-linux"
PACKAGE_FILES = frozenset({CLAUDE_PLUGIN_MANIFEST, CODEX_PLUGIN_MANIFEST, CODEX_MCP_PATH, LAUNCHER_PATH, PIN_PATH,
                           *NOTICE_PATHS, f"{SKILL_DIR}/SKILL.md"})
PACKAGE_FILE_PATTERNS = (re.compile(rf"{re.escape(SKILL_DIR)}/references/[A-Za-z0-9][A-Za-z0-9._-]*\.md"),)
CLAUDE_MANIFEST_KEYS = frozenset({"author", "description", "homepage", "keywords", "license", "mcpServers", "name",
                                  "repository", "version"})
CODEX_MANIFEST_KEYS = CLAUDE_MANIFEST_KEYS | {"interface", "skills"}
CODEX_INTERFACE_KEYS = frozenset({"capabilities", "category", "defaultPrompt", "developerName", "displayName",
                                  "longDescription", "shortDescription", "websiteURL"})
CODEX_SKILLS = "./skills/"
MARKETPLACE_KEYS = frozenset({"metadata", "name", "owner", "plugins"})
MARKETPLACE_METADATA_KEYS = frozenset({"description"})
MARKETPLACE_ENTRY_KEYS = ("category", "description", "name", "source", "version")
SKILL_FRONTMATTER_KEYS = frozenset({"name", "description", "author", "license", "platforms", "compatibility"})
FRONTMATTER_KEY = re.compile(r"([A-Za-z0-9_-]+):(?:\s|$)")
# A skill file holds only printable ASCII and newlines, and no `!`, so no host's directive syntax
# (`!` before a command or after a fence) and no line break or whitespace a host reads differently
# can appear; the builder emulates no host lexing.
SKILL_REFUSED_BYTE = re.compile(rb"[^\n\x20\x22-\x7e]")
# Nor does it hold a host substitution site, so no invocation input and no host value is spliced
# inside package text: `$ARGUMENTS` (and `$ARGUMENTS[N]`), `$` before a digit, and `${` (every
# `${CLAUDE_*}` and `${user_config.*}`). Named `$name` placeholders need the `arguments` front
# matter key, which SKILL_FRONTMATTER_KEYS excludes.
SKILL_SUBSTITUTION = re.compile(rb"\$(?:ARGUMENTS|[0-9]|\{)")
# Archive construction inputs, declared in every package record.
ARCHIVE_POLICY = {
    "format": "zip",
    "root": "",
    "ordering": "bytewise ascending UTF-8 path; directories end with /",
    "timestamp": "1980-01-01T00:00:00",
    "compression": "stored",
    "entry_types": ["directory", "file"],
    "links": "rejected",
    "permissions": "0755 for directories and listed executables; 0644 otherwise",
}
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
SYNTHETIC_ROUTE_RESULT = "synthetic-unallocated"
# Allowed declared route sets in allocation.routes; catalog is always required.
DECLARED_ROUTE_SETS = (frozenset({"catalog"}), frozenset({"account_zip", "catalog"}))
ALL_ROUTES = ("account_zip", "catalog")
MANIFEST_FILES = frozenset({"release-manifest.json", "release-manifest.json.sha256"})
TARGET = "x86_64-unknown-linux-gnu"
# Exact key sets of the build sub-records. validate_manifest owns them; the producers in
# construct do not use them and rely on construct's self-validation to catch drift.
TOOLCHAIN_KEYS = ("channel", "rustc", "rustc_commit", "llvm", "cargo", "cargo_commit", "host", "target")
RUNTIME_INPUT_KEYS = ("elf_interpreter", "needed_libraries", "minimum_glibc")
REPRODUCTION_KEYS = ("commands", "environment", "source", "host_tools", "equivalence")
CATALOG_IDENTITY = "computer-use-linux release builder"
CATALOG_EMAIL = "release-builder@computer-use-linux.invalid"

HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
NUMERIC = r"(?:0|[1-9][0-9]*)"
TRIPLE = rf"{NUMERIC}\.{NUMERIC}\.{NUMERIC}"
# Real: M.m.P or M.m.P+from.M.m.U. Synthetic identities carry a -synthetic.<label>
# prerelease so they can never equal an allocatable stable version.
FULL_VERSION = re.compile(
    rf"(?P<numeric>{TRIPLE})(?P<synthetic>-synthetic\.[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?"
    rf"(?:\+from\.(?P<upstream>{TRIPLE}))?"
)
PLACEHOLDER = re.compile(r"@[A-Z_]+@")
URL_SAFE = re.compile(r"[A-Za-z0-9:/._%+-]+")


class Refusal(Exception):
    """A precondition failed; nothing downstream may proceed."""


# --------------------------------------------------------------------------
# Strict records


def reject_duplicates(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise Refusal(f"duplicate JSON key: {key!r}")
        seen[key] = value
    return seen


def load_json_bytes(data, what):
    try:
        text = data.decode("utf-8")
        return json.loads(text, object_pairs_hook=reject_duplicates)
    # ValueError covers undecodable bytes, malformed JSON, and integers past the digit limit;
    # RecursionError, nesting too deep to parse.
    except (ValueError, RecursionError) as error:
        raise Refusal(f"{what} is not valid UTF-8 JSON: {error}") from None


def load_json_file(path, what):
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise Refusal(f"cannot read the {what}: {error}") from None
    return load_json_bytes(data, what), data


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(value):
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def require(condition, message):
    if not condition:
        raise Refusal(message)


def version_tuple(triple):
    return tuple(map(int, triple.split(".")))


def parse_version(full_version):
    match = FULL_VERSION.fullmatch(full_version) if isinstance(full_version, str) else None
    require(match is not None, f"invalid full version: {full_version!r}")
    upstream = match.group("upstream")
    require(upstream is None or version_tuple(match.group("numeric")) > version_tuple(upstream),
            f"full version {full_version!r} must be numerically above its +from. version")
    return match


def tag_for(full_version):
    return f"v{full_version}"


def catalog_bundle_name(full_version):
    """The construction output that carries refs/heads/catalog; it is not a release asset."""
    return f"computer-use-linux-{full_version}-catalog.bundle"


def runtime_url(full_version):
    tag = tag_for(full_version).replace("+", "%2B")
    return f"https://github.com/{REPOSITORY}/releases/download/{tag}/{RUNTIME_ASSET}"


def asset_names(full_version, routes=ALL_ROUTES):
    require(frozenset(routes) in DECLARED_ROUTE_SETS,
            "routes must be exactly ['catalog'] or ['account_zip', 'catalog']")
    names = {"runtime": RUNTIME_ASSET, "catalog": f"computer-use-linux-{full_version}-catalog.zip"}
    if "account_zip" in routes:
        names["account_zip"] = f"computer-use-linux-{full_version}-account.zip"
    return names


def safe_path(path):
    """Return True for a normalized relative POSIX path that cannot escape."""
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        return False
    if path.startswith("/") or path.endswith("/") or "//" in path:
        return False
    parts = path.split("/")
    return all(part not in ("", ".", "..") for part in parts) and str(PurePosixPath(path)) == path


# --------------------------------------------------------------------------
# Git and process helpers


def run(command, *, cwd=None, env=None, input_bytes=None, check=True):
    result = subprocess.run(
        command, cwd=cwd, env=env, input=input_bytes,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if check and result.returncode != 0:
        raise Refusal(
            f"command failed ({result.returncode}): {' '.join(map(str, command))}\n"
            + result.stderr.decode("utf-8", "replace").strip()
        )
    return result


def isolated_git_env(home):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "LC_ALL": "C",
        "TZ": "UTC",
    }
    return env


def git(repo, *args, env=None, input_bytes=None):
    base = env or {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    return run(["git", "-C", str(repo), *args], env=base, input_bytes=input_bytes).stdout


def git_text(repo, *args, env=None):
    return git(repo, *args, env=env).decode("utf-8").strip()


def show_blob(repo, commit, path):
    return git(repo, "show", f"{commit}:{path}")


# --------------------------------------------------------------------------
# Inputs


def builder_identity():
    """Return the clean builder revision and construction-input digests."""
    repo = git_text(BUILDER_DIR, "rev-parse", "--show-toplevel")
    revision = git_text(repo, "rev-parse", "--verify", "HEAD^{commit}")
    relative = [str((BUILDER_DIR / name).relative_to(repo)) for name in BUILDER_FILES]
    status = git_text(repo, "status", "--porcelain", "--untracked-files=all", "--", *relative)
    require(status == "", f"builder files differ from builder revision {revision}:\n{status}")
    # Compare bytes as well: skip-worktree and assume-unchanged hide edits from status.
    committed = {}
    for name, path in zip(BUILDER_FILES, relative):
        committed[name] = git(repo, "cat-file", "blob", f"{revision}:{path}")
        require((Path(repo) / path).read_bytes() == committed[name],
                f"builder files differ from builder revision {revision}: {path}")
    # Use the committed bytes just compared, never a second read that a concurrent edit could change.
    inputs_bytes, launcher = committed["inputs.json"], committed["launcher.sh"]
    inputs = load_json_bytes(inputs_bytes, "construction inputs")
    require(isinstance(inputs, dict), "construction inputs must be a JSON object")
    require(inputs.get("schema") == INPUTS_SCHEMA, "unsupported construction inputs schema")
    require(inputs.get("repository") == REPOSITORY, "construction inputs name another repository")
    return {
        "revision": revision,
        "inputs": inputs,
        "inputs_sha256": sha256_bytes(inputs_bytes),
        "launcher_template": launcher,
        "launcher_template_sha256": sha256_bytes(launcher),
    }


def read_source_version(repo, commit, path, kind):
    data = show_blob(repo, commit, path)
    if kind == "cargo":
        text = data.decode("utf-8")
        package = re.search(r"(?ms)^\[package\]\s*$(.*?)(?=^\[)", text)
        require(package is not None, "Cargo.toml has no [package] table")
        match = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', package.group(1))
        require(match is not None, "Cargo.toml has no package version")
        return match.group(1)
    record = load_json_bytes(data, path)
    require(isinstance(record, dict), f"{path} must be a JSON object")
    return record.get("version")


def require_known_keys(record, allowed, where):
    require(isinstance(record, dict), f"{where} must be a JSON object")
    extra = sorted(set(record) - set(allowed))
    require(not extra, f"{where} has keys outside its allowlist: {extra}")


def check_skill_file(data, where):
    """Refuse a skill file outside the skill-file policy; return its front matter keys.

    Every byte must be printable ASCII other than `!`, or a newline, and no host substitution site
    (SKILL_SUBSTITUTION) may appear. Front matter is then parsed conservatively, without YAML:
    top-level keys are unindented `key:` lines up to the closing `---`, and indented lines continue
    the key above. Anything else is refused.
    """
    refused = SKILL_REFUSED_BYTE.search(data)
    if refused is not None:
        position = refused.start()
        line = data.count(b"\n", 0, position) + 1
        raise Refusal(f"{where} line {line} holds {data[position:position + 1]!r}; "
                      "a skill file holds only printable ASCII other than `!`, and newlines")
    site = SKILL_SUBSTITUTION.search(data)
    if site is not None:
        line = data.count(b"\n", 0, site.start()) + 1
        raise Refusal(f"{where} line {line} holds {site.group()!r}; a skill file holds no host substitution site: "
                      "no `$ARGUMENTS`, no `$` before a digit, and no `${`")
    text = data.decode("ascii")
    lines = text.split("\n")
    keys = []
    if lines[0].rstrip() != "---":
        # Text that opens like front matter later is ambiguous.
        require(not text.lstrip().startswith("---"), f"{where} has front matter that cannot be parsed")
        return keys
    for number, line in enumerate(lines[1:], 2):
        if line.rstrip() == "---":
            break
        if not line.strip() or (line.startswith(" ") and keys):
            continue
        match = FRONTMATTER_KEY.match(line)
        require(match is not None, f"{where} front matter line {number} is not a top-level `key:` line")
        require(match.group(1) not in keys, f"{where} front matter repeats {match.group(1)!r}")
        keys.append(match.group(1))
    else:
        raise Refusal(f"{where} front matter has no closing ---")
    extra = sorted(set(keys) - SKILL_FRONTMATTER_KEYS)
    require(not extra, f"{where} front matter has keys outside its allowlist: {extra}")
    return keys


def check_package_content(files, directories, full_version, where, root=""):
    """Enforce the closed package-content policy on one package; raise Refusal.

    `files` maps package paths to bytes and `directories` lists the package's directory paths.
    `root` is "" for the account ZIP, and for the catalog its plugin root with a trailing "/";
    the catalog's only other file is its marketplace. The plugin manifests must name this plugin at
    this version and start only the bundled launcher, and nothing outside the allowlists may be
    packaged, so no other launch surface can load.
    """
    plugin = {path[len(root):]: data for path, data in files.items() if path.startswith(root)}
    if root:
        require(MARKETPLACE_PATH in files, f"{where} lacks {MARKETPLACE_PATH}")
    others = sorted(set(files) - {root + path for path in plugin} - {MARKETPLACE_PATH})
    require(not others, f"{where} has files outside its plugin root: {others}")
    for path in sorted(plugin):
        require(path in PACKAGE_FILES or any(pattern.fullmatch(path) for pattern in PACKAGE_FILE_PATTERNS),
                f"{where} has {root}{path}, outside the package allowlist")
    for directory in directories:
        require(any(path.startswith(directory + "/") for path in files),
                f"{where} has directory {directory}, which holds no allowed file")

    records = {}
    for path in NOTICE_PATHS:
        require(path in plugin, f"{where} lacks {root}{path}")
    for path in (CLAUDE_PLUGIN_MANIFEST, CODEX_PLUGIN_MANIFEST, CODEX_MCP_PATH):
        require(path in plugin, f"{where} lacks {root}{path}")
        records[path] = load_json_bytes(plugin[path], f"{where} {root}{path}")
    for path, allowed in ((CLAUDE_PLUGIN_MANIFEST, CLAUDE_MANIFEST_KEYS), (CODEX_PLUGIN_MANIFEST, CODEX_MANIFEST_KEYS),
                          (CODEX_MCP_PATH, {"mcpServers"})):
        require_known_keys(records[path], allowed, f"{where} {root}{path}")
    for path in (CLAUDE_PLUGIN_MANIFEST, CODEX_PLUGIN_MANIFEST):
        record = records[path]
        require(record.get("name") == PLUGIN_NAME and record.get("version") == full_version,
                f"{where} {root}{path} names {record.get('name')!r} {record.get('version')!r}, "
                f"not {PLUGIN_NAME!r} {full_version!r}")
    claude, codex = records[CLAUDE_PLUGIN_MANIFEST], records[CODEX_PLUGIN_MANIFEST]
    require(claude.get("mcpServers") == CLAUDE_MCP_SERVERS,
            f"{where} {root}{CLAUDE_PLUGIN_MANIFEST} must start only the bundled launcher")
    require(codex.get("mcpServers") == CODEX_MCP_REFERENCE,
            f"{where} {root}{CODEX_PLUGIN_MANIFEST} must take its MCP servers from {CODEX_MCP_REFERENCE}")
    require(codex.get("skills") == CODEX_SKILLS,
            f"{where} {root}{CODEX_PLUGIN_MANIFEST} must take its skills from {CODEX_SKILLS}")
    if "interface" in codex:
        require_known_keys(codex["interface"], CODEX_INTERFACE_KEYS,
                           f"{where} {root}{CODEX_PLUGIN_MANIFEST} interface")
    servers = records[CODEX_MCP_PATH].get("mcpServers")
    server = servers.get(PLUGIN_NAME) if isinstance(servers, dict) and set(servers) == {PLUGIN_NAME} else None
    # Besides the launch itself, only the names of host variables to pass through; no fixed values.
    passed = server.get("env_vars") if isinstance(server, dict) else None
    require(isinstance(server, dict) and set(server) == {*CODEX_MCP_LAUNCH, "env_vars"}
            and {key: server[key] for key in CODEX_MCP_LAUNCH} == CODEX_MCP_LAUNCH
            and isinstance(passed, list) and all(isinstance(name, str) for name in passed),
            f"{where} {root}{CODEX_MCP_PATH} must start only the bundled launcher")

    if root:
        market_where = f"{where} {MARKETPLACE_PATH}"
        marketplace = load_json_bytes(files[MARKETPLACE_PATH], market_where)
        require_known_keys(marketplace, MARKETPLACE_KEYS, market_where)
        require(marketplace.get("name") == MARKETPLACE_NAME,
                f"{market_where} must be named {MARKETPLACE_NAME!r}, not {marketplace.get('name')!r}")
        if "metadata" in marketplace:
            require_known_keys(marketplace["metadata"], MARKETPLACE_METADATA_KEYS, f"{market_where} metadata")
        plugins = marketplace.get("plugins")
        require(isinstance(plugins, list) and len(plugins) == 1 and isinstance(plugins[0], dict)
                and plugins[0].get("name") == PLUGIN_NAME,
                f"{market_where} must list exactly one plugin, {PLUGIN_NAME}")
        entry = plugins[0]
        check_keys(entry, MARKETPLACE_ENTRY_KEYS, f"{market_where} entry {PLUGIN_NAME}")
        require(entry["source"] == MARKETPLACE_SOURCE,
                f"{market_where} must route {PLUGIN_NAME} to source {MARKETPLACE_SOURCE!r}, not {entry['source']!r}")
        require(entry["version"] == full_version,
                f"{market_where} lists version {entry['version']!r}, not {full_version!r}")

    for path in sorted(plugin):
        if path.startswith("skills/"):
            check_skill_file(plugin[path], f"{where} {root}{path}")


def candidate_sources(repo, candidate):
    """Return the candidate's package inputs, read from raw Git blobs: (plugin source, notices, marketplace).

    The plugin source maps paths below PLUGIN_SOURCE to bytes, and the notices map each of NOTICE_PATHS
    to bytes. Every input must be a regular file in the candidate tree; links and other entry types are
    refused. These bytes are the ones the policy checks before the build and the ones construct
    packages after it; the exported tree only builds.
    """
    inputs = (PLUGIN_SOURCE, *NOTICE_PATHS, MARKETPLACE_PATH)
    with tempfile.TemporaryDirectory(prefix="cul-fork-release-git-") as home:
        env = isolated_git_env(home)
        # Defensive: `ls-tree` pathspecs already match whole path components.
        entries = [entry for entry in tree_listing(repo, candidate, env, *inputs)
                   if entry[2] in inputs or entry[2].startswith(PLUGIN_SOURCE + "/")]
        for mode, _, path in entries:
            require(mode in ("100644", "100755"), f"candidate {path} is not a regular file")
        bodies = read_blobs(repo, [oid for _, oid, _ in entries], env)
    files = {path: bodies[oid] for _, oid, path in entries}
    for path in (*NOTICE_PATHS, MARKETPLACE_PATH):
        require(path in files, f"candidate lacks {path}")
    source = {path[len(PLUGIN_SOURCE) + 1:]: data for path, data in files.items()
              if path.startswith(PLUGIN_SOURCE + "/")}
    require(source, f"candidate lacks {PLUGIN_SOURCE}")
    return source, {path: files[path] for path in NOTICE_PATHS}, files[MARKETPLACE_PATH]


def check_notice_coverage(repo, candidate):
    """Refuse a candidate holding or citing a third-party notice that the packages would not carry.

    Every entry under NOTICE_DIR, and every NOTICE_DIR/<name> that any blob in the candidate tree
    cites (as NOTICE_REFERENCE reads a citation), must be one of NOTICE_PATHS, so vendored code that
    cites a notice there cannot ship without it. A new notice is refused until NOTICE_PATHS adds it.
    """
    with tempfile.TemporaryDirectory(prefix="cul-fork-release-git-") as home:
        env = isolated_git_env(home)
        # Gitlinks name commits, not blobs; export_candidate refuses them.
        entries = [entry for entry in tree_listing(repo, candidate, env) if entry[0] != "160000"]
        bodies = read_blobs(repo, [oid for _, oid, _ in entries], env)
    notices = {path for _, _, path in entries if path.startswith(NOTICE_DIR + "/")}
    for _, oid, _ in entries:
        notices.update(f"{NOTICE_DIR}/{name.decode('ascii')}" for name in NOTICE_REFERENCE.findall(bodies[oid]))
    uncarried = sorted(notices - set(NOTICE_PATHS))
    require(not uncarried, f"candidate holds or cites third-party notices the packages do not carry: {uncarried}")


def candidate_package(sources):
    """Return the catalog files a construction packages from `sources`, before it renders the launcher and pin.

    plugin_package adds the notices as construct does; construct then replaces only the launcher and pin bodies.
    """
    source, notices, marketplace = sources
    package = plugin_package(source, notices, source.get(LAUNCHER_PATH), source.get(PIN_PATH))
    return catalog_files(marketplace, package)


def cargo_lock_version(repo, commit):
    text = show_blob(repo, commit, "Cargo.lock").decode("utf-8")
    versions = re.findall(
        r'(?m)^\[\[package\]\]\nname = "computer-use-linux"\nversion = "([^"]+)"\n(?!source)', text
    )
    require(len(versions) == 1, "Cargo.lock must hold one local computer-use-linux package")
    return versions[0]


def check_candidate(repo, candidate, full_version):
    require(HEX40.fullmatch(candidate or "") is not None, "candidate must be a full 40-hex commit ID")
    resolved = git_text(repo, "rev-parse", "--verify", f"{candidate}^{{commit}}")
    require(resolved == candidate, f"candidate {candidate} does not resolve to itself")
    for path, kind in VERSION_SOURCES:
        found = read_source_version(repo, candidate, path, kind)
        require(found == full_version, f"{path} version {found!r} != full version {full_version!r}")
    found = cargo_lock_version(repo, candidate)
    require(found == full_version, f"Cargo.lock version {found!r} != full version {full_version!r}")
    sources = candidate_sources(repo, candidate)
    check_notice_coverage(repo, candidate)
    check_package_content(candidate_package(sources), (), full_version, "candidate", f"{CATALOG_PLUGIN_ROOT}/")
    return {
        "sources": sources,
        "tree": git_text(repo, "rev-parse", f"{candidate}^{{tree}}"),
        "commit_time": int(git_text(repo, "show", "-s", "--format=%ct", candidate)),
        "cargo_lock_sha256": sha256_bytes(show_blob(repo, candidate, "Cargo.lock")),
        "divergence_record_sha256": sha256_bytes(show_blob(repo, candidate, DIVERGENCE_RECORD_PATH)),
    }


def check_baseline(path, candidate, divergence_sha256, version):
    record, data = load_json_file(path, "incorporated-baseline record")
    require(isinstance(record, dict), "incorporated-baseline record must be a JSON object")
    require(record.get("schema") == BASELINE_SCHEMA, "unsupported incorporated-baseline schema")
    incorporation = record.get("incorporation")
    require(isinstance(incorporation, dict), "baseline lacks an incorporation object")
    require(incorporation.get("candidate_commit") == candidate, "baseline binds another candidate")
    require(
        incorporation.get("divergence_record_sha256") == divergence_sha256,
        "baseline divergence record digest differs from the candidate's divergence record",
    )
    upstream = record.get("version")
    require(isinstance(upstream, str) and re.fullmatch(TRIPLE, upstream), "baseline lacks a stable version")
    numeric, suffix = version.group("numeric"), version.group("upstream")
    major_minor = lambda value: value.split(".")[:2]
    require(major_minor(numeric) == major_minor(upstream), "full version leaves the baseline major/minor line")
    require(version_tuple(numeric) >= version_tuple(upstream), "numeric version is below the incorporated baseline")
    if suffix is None:
        require(numeric == upstream, "a plain full version must equal the incorporated baseline")
    else:
        require(suffix == upstream, "+from. suffix differs from the incorporated baseline")
    return sha256_bytes(data)


def route_identity(full_version):
    return f"{PLUGIN_NAME}@{full_version}"


def check_routes(routes, full_version, synthetic, where):
    """Require declared routes in DECLARED_ROUTE_SETS, each {rule, identity, result}, bound to the full version."""
    require(isinstance(routes, dict) and frozenset(routes) in DECLARED_ROUTE_SETS,
            f"{where} routes must be exactly ['catalog'] or ['account_zip', 'catalog']")
    for name in sorted(routes):
        route = routes[name]
        check_keys(route, ("rule", "identity", "result"), f"route {name}")
        require(all(isinstance(route[k], str) and route[k] for k in route), f"route {name} has empty fields")
        require(route["identity"] == route_identity(full_version), f"route {name} identity differs from full version")
        if synthetic:
            require(route["result"] == SYNTHETIC_ROUTE_RESULT,
                    f"route {name} result must be {SYNTHETIC_ROUTE_RESULT} in a synthetic manifest")
        else:
            require(route["result"] != SYNTHETIC_ROUTE_RESULT,
                    f"route {name} result {SYNTHETIC_ROUTE_RESULT} is not a real allocation result")
    return tuple(sorted(routes))


def synthetic_allocation(version, routes=ALL_ROUTES):
    require(frozenset(routes) in DECLARED_ROUTE_SETS,
            "synthetic routes must be exactly ['catalog'] or ['account_zip', 'catalog']")
    identity = route_identity(version.group(0))
    templates = {
        "account_zip": {
            "rule": "account plugin name and stored full version",
            "identity": identity,
            "result": SYNTHETIC_ROUTE_RESULT,
        },
        "catalog": {
            "rule": "catalog plugin name and version at the immutable catalog commit",
            "identity": identity,
            "result": SYNTHETIC_ROUTE_RESULT,
        },
    }
    return {
        "synthetic": True,
        "numeric_version": version.group("numeric"),
        "full_version": version.group(0),
        "inventory_sha256": None,
        "allocation_receipt_sha256": None,
        "routes": {name: templates[name] for name in sorted(routes)},
    }


def release_destinations(full_version):
    """Every destination a manifest binds: the release (tag and assets) and the catalog's stable ref."""
    return {
        "release": {"repository": REPOSITORY, "tag_ref": f"refs/tags/{tag_for(full_version)}"},
        "catalog": {"repository": REPOSITORY, "stable_ref": STABLE_REF},
    }


def real_allocation(path, version, candidate, baseline_sha256):
    receipt, data = load_json_file(path, "allocation receipt")
    require(isinstance(receipt, dict), "allocation receipt must be a JSON object")
    require(receipt.get("schema") == RECEIPT_SCHEMA, "unsupported allocation receipt schema")
    require(receipt.get("kind") == "allocation", "receipt is not an allocation receipt")
    require(receipt.get("status") == "pass", "allocation receipt did not pass")
    require("manifest_sha256" in receipt and receipt["manifest_sha256"] is None,
            "allocation receipt must carry a null manifest_sha256")
    identities = receipt.get("identities")
    require(isinstance(identities, dict), "allocation receipt lacks identities")
    expected = {
        "candidate_commit": candidate,
        "incorporated_baseline_sha256": baseline_sha256,
        "numeric_version": version.group("numeric"),
        "full_version": version.group(0),
    }
    for key, value in expected.items():
        require(identities.get(key) == value, f"allocation receipt {key} does not match construction")
    inventory = identities.get("inventory_sha256")
    require(isinstance(inventory, str) and HEX64.fullmatch(inventory), "allocation receipt lacks inventory_sha256")
    routes = identities.get("routes")
    check_routes(routes, version.group(0), False, "allocation receipt")
    require(identities.get("destinations") == release_destinations(version.group(0)),
            "allocation receipt destinations must be exactly the release and catalog destinations this "
            f"construction binds: {release_destinations(version.group(0))}")
    return {
        "synthetic": False,
        "numeric_version": version.group("numeric"),
        "full_version": version.group(0),
        "inventory_sha256": inventory,
        "allocation_receipt_sha256": sha256_bytes(data),
        "routes": routes,
    }


def check_publication_identities(record, where):
    """Check a tag object, its type, and a release ID: each well formed, or explicitly null before it exists."""
    tag_object, tag_type, release_id = (record[key] for key in PUBLICATION_IDENTITIES)
    require(tag_type is None or tag_type in ("tag", "commit"), f'{where} tag_object_type must be "tag", "commit", or null')
    require((tag_object is None) == (tag_type is None), f"{where} tag object and type must both be present or both null")
    require(tag_object is None or is_hex(tag_object, HEX40), f"{where} has an invalid tag object")
    require(release_id is None or (type(release_id) is int and release_id > 0),
            f"{where} release_id must be positive or null")


def publication_state(path, full_version):
    """Return the tag and release identities that a passing publication-state record observed.

    The builder defines the record: exactly `schema`, `status`, `repository`, `tag_ref`, and
    PUBLICATION_IDENTITIES as the manifest's publication block spells them, each null when that tag
    or release does not exist at the version's release destination.
    """
    state, _ = load_json_file(path, "publication-state record")
    check_keys(state, ("schema", "status", "repository", "tag_ref", *PUBLICATION_IDENTITIES), "publication-state record")
    require(state["schema"] == PUBLICATION_STATE_SCHEMA, "unsupported publication-state schema")
    require(state["status"] == "pass", f"publication-state record status is {state['status']!r}, not 'pass'")
    destination = release_destinations(full_version)["release"]
    require({"repository": state["repository"], "tag_ref": state["tag_ref"]} == destination,
            f"publication-state record observed another destination than {destination}")
    check_publication_identities(state, "publication-state record")
    return {key: state[key] for key in PUBLICATION_IDENTITIES}


# --------------------------------------------------------------------------
# Runtime construction


EXPORT_MODES = {"100644": 0o644, "100755": 0o755, "120000": None}


def read_blobs(repo, oids, env):
    """Return raw blob bodies from git cat-file --batch, which applies no filters."""
    unique = sorted(set(oids))
    output = git(repo, "cat-file", "--batch", env=env, input_bytes="".join(f"{o}\n" for o in unique).encode())
    bodies, offset = {}, 0
    for oid in unique:
        end = output.index(b"\n", offset)
        header = output[offset:end].decode("ascii").split()
        require(len(header) == 3 and header[0] == oid and header[1] == "blob", f"candidate object {oid} is not a blob")
        size = int(header[2])
        bodies[oid] = output[end + 1:end + 1 + size]
        offset = end + 1 + size + 1
    return bodies


def tree_listing(repo, commit, env, *paths):
    """Return (mode, oid, path) for each non-tree entry of `commit` under `paths` (all when none), via raw Git."""
    listing = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths, env=env)
    entries = []
    for record in filter(None, listing.split(b"\0")):
        meta, raw_path = record.split(b"\t", 1)
        mode, _, oid = meta.decode("ascii").split()
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            raise Refusal(f"candidate path is not UTF-8: {raw_path!r}") from None
        entries.append((mode, oid, path))
    # Git writes no such tree, but one can be made by hand. The readers here would take the last entry while
    # the export creates the first and refuses the second, so refuse it here, once, with one message.
    seen, repeated = set(), set()
    for _, _, path in entries:
        (repeated if path in seen else seen).add(path)
    require(not repeated, f"candidate tree repeats a path: {sorted(repeated)}")
    return entries


def export_candidate(repo, candidate, destination, scratch):
    """Materialize exactly the candidate tree from raw blobs, for the build only.

    No checkout runs, so no attributes (in-tree, `$GIT_DIR/info/attributes`, or
    `core.attributesFile`), filters, line-ending conversion, or local files apply.
    Every link must resolve inside the exported tree, so the build cannot read a
    host file through one. This is not confinement: build-time code still runs
    with the invoking account's authority.
    """
    env = isolated_git_env(scratch)
    entries = tree_listing(repo, candidate, env)
    for mode, _, path in entries:
        require(mode != "160000", f"candidate tree holds a submodule (gitlink): {path}")
        require(mode in EXPORT_MODES, f"candidate tree entry {path} has unsupported mode {mode}")
        require(safe_path(path), f"candidate tree has an unsafe path: {path!r}")
    paths = {path for _, _, path in entries}
    for _, _, path in entries:
        parts = path.split("/")
        require(not any("/".join(parts[:depth]) in paths for depth in range(1, len(parts))),
                f"candidate tree entry {path} lies beneath another entry")
    bodies = read_blobs(repo, [oid for _, oid, _ in entries], env)
    destination.mkdir(parents=True)
    # Work under the resolved root, for two reasons. The parent guard below compares a parent's real path with
    # its path under the root, which would always differ under an alias. And each entry is created at the
    # path that is later resolved, so an entry whose real path is too long to resolve cannot be created.
    root = Path(os.path.realpath(destination))
    for mode, oid, path in entries:
        target = root / path
        try:
            # Behind the lexical checks above, ask the filesystem before creating anything: refuse an entry
            # with an existing parent that it reports as a link. Scratch that folds case or normalizes names is
            # not supported. There distinct paths can name one entry, and non-strict realpath can report a
            # linked parent as its own path, so this guard is no guarantee there.
            require(os.path.realpath(target.parent) == str(target.parent),
                    f"candidate tree entry {path} lies beneath a link")
            target.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                require(bodies[oid] and b"\0" not in bodies[oid],
                        f"candidate link {path} has an empty or NUL-bearing target")
                os.symlink(os.fsdecode(bodies[oid]), target)
            else:
                # Exclusive creation never follows an existing entry, a link included.
                with open(target, "xb") as handle:
                    handle.write(bodies[oid])
                os.chmod(target, EXPORT_MODES[mode])
        except OSError as error:
            raise Refusal(f"cannot write candidate entry {path}: {error.strerror or error}") from None
        except (RecursionError, ValueError) as error:  # too deep to create, or unencodable on this host
            raise Refusal(f"cannot write candidate entry {path}: {type(error).__name__}") from None
    # Resolve only once every entry exists, so a link through another link resolves as the build sees it.
    # On supported scratch, nothing is written or read through a link before this check: each entry's
    # parents held no link when it was created, and each entry was created anew. A link that cannot be
    # resolved (a loop, a file used as a directory, or a spelling too long to examine) refuses, since the
    # check cannot say where it leads. Before 3.13, realpath does not check that a regular file is a
    # directory, and fails on one only when it looks up a name beneath it. So a link that uses a file as a
    # directory without naming anything beneath it ("f/..", "f/.", "f/") is not refused for that: unless it
    # resolves outside or cannot be resolved otherwise, it exports broken, as a dangling one does, and
    # nothing can be read through it.
    for mode, oid, path in entries:
        if mode == "120000":
            try:
                resolved = os.path.realpath(root / path, strict=os.path.ALLOW_MISSING)
            except OSError as error:
                raise Refusal(f"candidate link {path} cannot be resolved: {error.strerror or error}") from None
            except RecursionError:  # before 3.13, realpath follows a chain of links recursively
                raise Refusal(f"candidate link {path} cannot be resolved: RecursionError") from None
            require(Path(resolved).is_relative_to(root),
                    f"candidate link {path} resolves outside the exported tree: {os.fsdecode(bodies[oid])!r}")


def refuse_ambient_cargo_config(source):
    for parent in source.parents:
        for name in ("config", "config.toml"):
            candidate = parent / ".cargo" / name
            require(not candidate.exists(), f"ambient Cargo configuration would affect the build: {candidate}")


def tool_identity(name, version_args):
    path = shutil.which(name)
    require(path is not None, f"required build tool not found: {name}")
    resolved = os.path.realpath(path)
    first = run([path, *version_args]).stdout.decode("utf-8", "replace").splitlines()
    return {"version": first[0] if first else "", "sha256": sha256_file(resolved)}


def toolchain_identity(env, pinned, target):
    rustc = run(["rustc", "-vV"], env=env).stdout.decode("utf-8")
    fields = dict(line.split(": ", 1) for line in rustc.splitlines()[1:] if ": " in line)
    require(fields.get("release") == pinned, f"rustc release {fields.get('release')!r} != pinned {pinned!r}")
    cargo = run(["cargo", "-vV"], env=env).stdout.decode("utf-8")
    cargo_fields = dict(line.split(": ", 1) for line in cargo.splitlines()[1:] if ": " in line)
    require(cargo_fields.get("release") == pinned, f"cargo release {cargo_fields.get('release')!r} != pinned {pinned!r}")
    require(fields.get("host") == target, f"build host {fields.get('host')!r} != target {target!r}")
    return {
        "channel": pinned,
        "rustc": rustc.splitlines()[0],
        "rustc_commit": fields.get("commit-hash"),
        "llvm": fields.get("LLVM version"),
        "cargo": cargo.splitlines()[0],
        "cargo_commit": cargo_fields.get("commit-hash"),
        "host": fields.get("host"),
        "target": target,
    }


def rustflags(source, cargo_home):
    """The rustc flags of every build, one argument each."""
    return ["-D", "warnings", f"--remap-path-prefix={source}=/source", f"--remap-path-prefix={cargo_home}=/cargo"]


def build_environment(source, cargo_home, target_dir, toolchain, commit_time):
    flags = rustflags(source, cargo_home)
    # CARGO_ENCODED_RUSTFLAGS splits only at 0x1F, so a path holding a space stays one argument;
    # RUSTFLAGS would split it at the space.
    require(not any("\x1f" in flag for flag in flags), "build paths must not contain the byte 0x1F")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(cargo_home.parent)),
        "CARGO_HOME": str(cargo_home),
        "CARGO_TARGET_DIR": str(target_dir),
        "CARGO_INCREMENTAL": "0",
        "CARGO_TERM_COLOR": "never",
        "RUSTUP_TOOLCHAIN": toolchain,
        "CARGO_ENCODED_RUSTFLAGS": "\x1f".join(flags),
        "SOURCE_DATE_EPOCH": str(commit_time),
        "LC_ALL": "C",
        "TZ": "UTC",
    }
    if "RUSTUP_HOME" in os.environ:
        env["RUSTUP_HOME"] = os.environ["RUSTUP_HOME"]
    return env


def build_runtime(source, scratch, inputs, commit_time):
    """Build the runtime in an isolated Cargo home; return (path, build record)."""
    target = inputs["target"]
    cargo_home = scratch / "cargo-home"
    target_dir = source / "target"
    cargo_home.mkdir()
    refuse_ambient_cargo_config(source)
    env = build_environment(source, cargo_home, target_dir, inputs["rust_toolchain"], commit_time)
    toolchain = toolchain_identity(env, inputs["rust_toolchain"], target)
    fetch = ["cargo", "fetch", "--locked", "--target", target]
    build = ["cargo", "build", "--frozen", "--release", "--target", target, "--bin", RUNTIME_NAME]
    run(fetch, cwd=source, env=env)
    result = run(build, cwd=source, env=env)
    sys.stderr.write(result.stderr.decode("utf-8", "replace"))
    runtime = target_dir / target / "release" / RUNTIME_NAME
    require(runtime.is_file(), "cargo did not produce the runtime")
    record = {
        "toolchain": toolchain,
        "reproduction": {
            "commands": [fetch, build],
            "environment": {
                "CARGO_HOME": "fresh empty directory, remapped to /cargo",
                "CARGO_INCREMENTAL": "0",
                "CARGO_ENCODED_RUSTFLAGS": "\x1f".join(rustflags("<source>", "<cargo-home>")),
                "RUSTUP_TOOLCHAIN": inputs["rust_toolchain"],
                "SOURCE_DATE_EPOCH": str(commit_time),
                "LC_ALL": "C",
                "TZ": "UTC",
            },
            "source": "candidate tree materialized from raw Git blobs; no attributes, filters, or local files",
            "host_tools": {
                "cc": tool_identity("cc", ["--version"]),
                "ld": tool_identity("ld", ["--version"]),
            },
            "equivalence": "byte-identical outputs require the same candidate, builder revision, toolchain, and host tools",
        },
    }
    return runtime, record


def elf_runtime_inputs(runtime):
    headers = run(["readelf", "-W", "-l", "-d", str(runtime)]).stdout.decode("utf-8", "replace")
    interpreter = re.search(r"\[Requesting program interpreter: ([^\]]+)\]", headers)
    needed = re.findall(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]", headers)
    symbols = run(["readelf", "-W", "--dyn-syms", str(runtime)]).stdout.decode("utf-8", "replace")
    glibc = {tuple(map(int, v.split("."))) for v in re.findall(r"@GLIBC_([0-9]+(?:\.[0-9]+)+)", symbols)}
    require(interpreter is not None, "runtime has no ELF program interpreter")
    return {
        "elf_interpreter": interpreter.group(1),
        "needed_libraries": sorted(needed),
        "minimum_glibc": "GLIBC_" + ".".join(map(str, max(glibc))) if glibc else None,
    }


def contained_env(home):
    """A desktop-free environment: no display, session bus, or user state."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_STATE_HOME": str(home / "state"),
        "XDG_RUNTIME_DIR": str(home / "runtime"),
        "DBUS_SESSION_BUS_ADDRESS": "disabled:",
        "LC_ALL": "C",
    }


def mcp_server_version(command, env, timeout=30):
    """Start an MCP stdio server, send initialize, and return serverInfo.version."""
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "fork-release-builder", "version": "0"}},
    }
    # stderr goes to a file: a live server never closes it, and a full pipe
    # would stall a server that logs before answering.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        try:
            try:
                process.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
                process.stdin.flush()
            except BrokenPipeError:
                pass  # It exited early; the closed stdout below reports why.
            deadline = time.monotonic() + timeout
            buffer = b""
            while b"\n" not in buffer:
                remaining = deadline - time.monotonic()
                require(remaining > 0, "runtime did not answer initialize in time")
                ready, _, _ = select.select([process.stdout], [], [], remaining)
                if not ready:
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    errors.seek(0)
                    raise Refusal("runtime closed stdout before answering initialize: "
                                  + errors.read().decode("utf-8", "replace")[-2000:])
                buffer += chunk
            response = load_json_bytes(buffer.split(b"\n", 1)[0], "initialize response")
            # Only a JSON-RPC result answering this request (ID 1, an integer, and no error) reports the version.
            require(isinstance(response, dict) and response.get("jsonrpc") == "2.0"
                    and type(response.get("id")) is int and response["id"] == 1
                    and isinstance(response.get("result"), dict) and "error" not in response,
                    f"runtime's first message is not a JSON-RPC 2.0 result for initialize (ID 1): {response!r:.200}")
            info = response["result"].get("serverInfo")
            info = info if isinstance(info, dict) else {}
            require(info.get("name") == RUNTIME_NAME, f"unexpected server name {info.get('name')!r}")
            return info.get("version")
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()


# --------------------------------------------------------------------------
# Packages


def launcher_values(full_version):
    return {"@FULL_VERSION@": full_version, "@RUNTIME_URL@": runtime_url(full_version)}


def render_launcher(template, full_version):
    """Replace each bound template line, which must be the placeholder's only occurrence."""
    values = launcher_values(full_version)
    require(URL_SAFE.fullmatch(values["@RUNTIME_URL@"]) is not None, "runtime URL has unsafe characters")
    text = template.decode("utf-8")
    lines = text.split("\n")
    for prefix, placeholder in LAUNCHER_BINDINGS:
        require(text.count(placeholder) == 1 and lines.count(prefix + placeholder) == 1,
                f"launcher template must contain {placeholder} once, as the line {prefix}{placeholder}")
        lines[lines.index(prefix + placeholder)] = prefix + values[placeholder]
    text = "\n".join(lines)
    require(PLACEHOLDER.search(text) is None, "launcher template has an unknown placeholder")
    return text.encode("utf-8")


def unrender_launcher(launcher, full_version, where):
    """Invert render_launcher: restore each bound line, which must occur exactly once, to its placeholder."""
    try:
        lines = launcher.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise Refusal(f"{where} launcher is not UTF-8") from None
    values = launcher_values(full_version)
    for prefix, placeholder in LAUNCHER_BINDINGS:
        rendered = prefix + values[placeholder]
        require(lines.count(rendered) == 1, f"{where} launcher must hold the line {rendered} exactly once")
        lines[lines.index(rendered)] = prefix + placeholder
    return "\n".join(lines).encode("utf-8")


def pin_record(full_version, runtime_sha256):
    return f"{full_version} {runtime_sha256} {RUNTIME_ASSET}\n".encode("utf-8")


def plugin_package(source_files, notices, launcher, pin):
    files = dict(source_files)
    require(LAUNCHER_PATH in files and PIN_PATH in files, "package source lacks the launcher or pin file")
    present = sorted(set(notices) & set(files))
    require(not present, f"package source already has {present}; the builder adds the notices")
    files[LAUNCHER_PATH] = launcher
    files[PIN_PATH] = pin
    files.update(notices)
    return files


def tree_entries(files, executables):
    """Expand files into sorted inventory entries, adding parent directories."""
    entries = {}
    for path, data in files.items():
        require(safe_path(path), f"unsafe package path: {path!r}")
        parts = path.split("/")
        for depth in range(1, len(parts)):
            entries["/".join(parts[:depth])] = {"type": "directory", "mode": "0755", "size": None, "sha256": None}
        entries[path] = {
            "type": "file",
            "mode": "0755" if path in executables else "0644",
            "size": len(data),
            "sha256": sha256_bytes(data),
        }
    return [{"path": path, **entries[path]} for path in sorted(entries, key=zip_name_for(entries))]


def zip_name_for(entries):
    return lambda path: (path + "/" if entries[path]["type"] == "directory" else path).encode("utf-8")


def zip_bytes(inventory, files):
    """Encode an inventory and its file bodies as the one archive the policy allows."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for entry in inventory:
            directory = entry["type"] == "directory"
            info = zipfile.ZipInfo(entry["path"] + ("/" if directory else ""), date_time=ZIP_EPOCH)
            info.create_system = 3
            info.compress_type = zipfile.ZIP_STORED
            kind = stat.S_IFDIR if directory else stat.S_IFREG
            info.external_attr = ((kind | int(entry["mode"], 8)) << 16) | (0x10 if directory else 0)
            archive.writestr(info, b"" if directory else files[entry["path"]])
    return buffer.getvalue()


def write_zip(destination, inventory, files):
    Path(destination).write_bytes(zip_bytes(inventory, files))


def catalog_files(marketplace, package_files):
    files = {MARKETPLACE_PATH: marketplace}
    for path, data in package_files.items():
        files[f"{CATALOG_PLUGIN_ROOT}/{path}"] = data
    return files


def catalog_commit(files, executables, scratch, commit_time, full_version, candidate, runtime_sha256):
    """Write the catalog tree and a parentless commit into a scratch repository."""
    repo = scratch / "catalog.git"
    env = isolated_git_env(scratch)
    run(["git", "init", "--quiet", "--bare", str(repo)], env=env)

    def write_tree(prefix):
        children = {}
        for path in files:
            if prefix and not path.startswith(prefix + "/"):
                continue
            rest = path[len(prefix) + 1:] if prefix else path
            children.setdefault(rest.split("/", 1)[0], "/" in rest)
        lines = []
        for name, is_dir in sorted(children.items()):
            full = f"{prefix}/{name}" if prefix else name
            if is_dir:
                lines.append(f"040000 tree {write_tree(full)}\t{name}")
            else:
                blob = git(repo, "hash-object", "-w", "--stdin", env=env, input_bytes=files[full]).decode().strip()
                mode = "100755" if full in executables else "100644"
                lines.append(f"{mode} blob {blob}\t{name}")
        return git(repo, "mktree", env=env, input_bytes=("\n".join(lines) + "\n").encode()).decode().strip()

    tree = write_tree("")
    stamp = f"{commit_time} +0000"
    commit_env = {
        **env,
        "GIT_AUTHOR_NAME": CATALOG_IDENTITY, "GIT_AUTHOR_EMAIL": CATALOG_EMAIL, "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_NAME": CATALOG_IDENTITY, "GIT_COMMITTER_EMAIL": CATALOG_EMAIL, "GIT_COMMITTER_DATE": stamp,
    }
    message = (
        f"computer-use-linux {full_version} catalog\n\n"
        f"Candidate-Commit: {candidate}\nRuntime-SHA256: {runtime_sha256}\n"
    )
    commit = git(repo, "commit-tree", tree, env=commit_env, input_bytes=message.encode()).decode().strip()
    git(repo, "update-ref", "refs/heads/catalog", commit, env=env)
    return repo, tree, commit


def package_record(asset, archive_bytes, full_version, launcher, pin, runtime_sha256, inventory, launcher_path, pin_path):
    return {
        "asset": asset,
        "sha256": sha256_bytes(archive_bytes),
        "full_version": full_version,
        "launcher_path": launcher_path,
        "launcher_sha256": sha256_bytes(launcher),
        "runtime_sha256": runtime_sha256,
        "pin_path": pin_path,
        "pin_sha256": sha256_bytes(pin),
        "archive": dict(ARCHIVE_POLICY),
        "executables": [launcher_path],
        "inventory": inventory,
    }


# --------------------------------------------------------------------------
# construct


def construct(args):
    builder = builder_identity()
    inputs = builder["inputs"]
    version = parse_version(args.full_version)
    full_version = version.group(0)
    synthetic = version.group("synthetic") is not None
    require(synthetic == args.synthetic,
            "use --synthetic exactly for a -synthetic.<label> full version, and an allocation receipt otherwise")
    repo = Path(args.source_repo).resolve()
    candidate = args.candidate
    source_record = check_candidate(repo, candidate, full_version)
    baseline_sha256 = check_baseline(args.baseline, candidate, source_record["divergence_record_sha256"], version)
    if synthetic:
        require(args.publication_state is None, "a synthetic construction takes no --publication-state")
        allocation = synthetic_allocation(version)
    else:
        require(args.allocation_receipt is not None, "a real construction needs --allocation-receipt")
        allocation = real_allocation(args.allocation_receipt, version, candidate, baseline_sha256)
        require(args.publication_state is not None, "a real construction needs --publication-state")
        observed = publication_state(args.publication_state, full_version)
        # The manifest binds null identities, which is true only while no tag or release exists.
        require(all(value is None for value in observed.values()),
                f"{tag_for(full_version)} or a release of it already exists ({observed}); "
                "construct refuses to renew a unit after a tag or release exists")
    latest = None
    if args.latest_observation is not None:
        try:
            latest = sha256_file(args.latest_observation)
        except OSError as error:
            raise Refusal(f"cannot read the latest observation: {error}") from None

    output = Path(args.output).resolve()
    require(not output.exists() or not any(output.iterdir()), f"output directory is not empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="cul-fork-release-"))
    try:
        source = scratch / "source"
        export_candidate(repo, candidate, source, scratch)
        runtime_built, build_record = BUILD_RUNTIME(source, scratch, inputs, source_record["commit_time"])
        routes = tuple(sorted(allocation["routes"]))
        names = asset_names(full_version, routes)
        runtime_out = output / names["runtime"]
        shutil.copyfile(runtime_built, runtime_out)
        os.chmod(runtime_out, 0o755)
        runtime_sha256 = sha256_file(runtime_out)
        probe_home = scratch / "probe-home"
        probe_home.mkdir()
        reported = MCP_SERVER_VERSION([str(runtime_out), "mcp"], contained_env(probe_home))
        require(reported == full_version, f"runtime reports version {reported!r}, expected {full_version!r}")

        launcher = render_launcher(builder["launcher_template"], full_version)
        pin = pin_record(full_version, runtime_sha256)
        # Package the raw-blob bytes check_candidate checked, not the build tree that build-time code could alter.
        package_source, notices, marketplace = source_record["sources"]
        package = plugin_package(package_source, notices, launcher, pin)
        assets = [
            {"name": names["runtime"], "role": "runtime",
             "size": runtime_out.stat().st_size, "sha256": runtime_sha256},
        ]
        packages = {}
        if "account_zip" in routes:
            account_inventory = tree_entries(package, {LAUNCHER_PATH})
            write_zip(output / names["account_zip"], account_inventory, package)
            account_bytes = (output / names["account_zip"]).read_bytes()
            assets.append({"name": names["account_zip"], "role": "account_zip",
                           "size": len(account_bytes), "sha256": sha256_bytes(account_bytes)})
            packages["account_zip"] = package_record(
                names["account_zip"], account_bytes, full_version, launcher, pin, runtime_sha256,
                account_inventory, LAUNCHER_PATH, PIN_PATH)
        catalog = catalog_files(marketplace, package)
        catalog_launcher = f"{CATALOG_PLUGIN_ROOT}/{LAUNCHER_PATH}"
        catalog_inventory = tree_entries(catalog, {catalog_launcher})
        write_zip(output / names["catalog"], catalog_inventory, catalog)
        catalog_repo, tree, commit = catalog_commit(
            catalog, {catalog_launcher}, scratch, source_record["commit_time"], full_version, candidate, runtime_sha256,
        )
        bundle = output / catalog_bundle_name(full_version)
        run(["git", "-C", str(catalog_repo), "bundle", "create", "--quiet", str(bundle), "refs/heads/catalog"],
            env=isolated_git_env(scratch))

        catalog_bytes = (output / names["catalog"]).read_bytes()
        assets.append({"name": names["catalog"], "role": "catalog",
                       "size": len(catalog_bytes), "sha256": sha256_bytes(catalog_bytes)})
        packages["catalog"] = package_record(
            names["catalog"], catalog_bytes, full_version, launcher, pin, runtime_sha256,
            catalog_inventory, catalog_launcher, f"{CATALOG_PLUGIN_ROOT}/{PIN_PATH}")
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "repository": REPOSITORY,
            "procedure_revision": builder["revision"],
            "candidate_commit": candidate,
            "divergence_record_sha256": source_record["divergence_record_sha256"],
            "incorporated_baseline_sha256": baseline_sha256,
            "latest_observation_sha256": latest,
            "allocation": allocation,
            "build": {
                "builder_revision": builder["revision"],
                "toolchain": build_record["toolchain"],
                "locked_inputs": {
                    "source_tree": source_record["tree"],
                    "cargo_lock_sha256": source_record["cargo_lock_sha256"],
                    "construction_inputs_sha256": builder["inputs_sha256"],
                    "launcher_template_sha256": builder["launcher_template_sha256"],
                },
                "runtime_inputs": ELF_RUNTIME_INPUTS(runtime_out),
                "reproduction": build_record["reproduction"],
            },
            "profile": inputs["profile"],
            "runtime": {
                "name": RUNTIME_NAME,
                "reported_version": reported,
                "size": runtime_out.stat().st_size,
                "sha256": runtime_sha256,
                "asset": {
                    "repository": REPOSITORY,
                    "tag": tag_for(full_version),
                    "name": names["runtime"],
                    "download_url": runtime_url(full_version),
                },
            },
            "assets": sorted(assets, key=lambda asset: asset["name"]),
            "packages": packages,
            "catalog": {
                "repository": REPOSITORY,
                "commit": commit,
                "tree": tree,
                "path": MARKETPLACE_PATH,
                "stable_ref": STABLE_REF,
            },
            "publication": {
                "repository": REPOSITORY,
                "tag_ref": f"refs/tags/{tag_for(full_version)}",
                "source_commit": candidate,
                "tag_object": None,
                "tag_object_type": None,
                "release_id": None,
            },
        }
        validate_manifest(manifest)
        verify_outputs(manifest, output)
        manifest_bytes = canonical_json(manifest)
        (output / "release-manifest.json").write_bytes(manifest_bytes)
        (output / "release-manifest.json.sha256").write_text(
            f"{sha256_bytes(manifest_bytes)}  release-manifest.json\n", encoding="utf-8")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print(json.dumps({
        "status": "constructed",
        "manifest_sha256": sha256_bytes(manifest_bytes),
        "synthetic": synthetic,
        "full_version": full_version,
        "runtime_sha256": runtime_sha256,
        "catalog_commit": commit,
        "output": str(output),
    }, indent=2))


# Indirections that unit tests replace with fixtures; the CLI always builds.
BUILD_RUNTIME = build_runtime
MCP_SERVER_VERSION = mcp_server_version
ELF_RUNTIME_INPUTS = elf_runtime_inputs


# --------------------------------------------------------------------------
# validate


def check_keys(value, keys, where):
    require(isinstance(value, dict), f"{where} must be an object")
    missing, extra = set(keys) - set(value), set(value) - set(keys)
    require(not missing, f"{where} is missing {sorted(missing)}")
    require(not extra, f"{where} has unexpected {sorted(extra)}")


def is_hex(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def check_inventory(inventory, where, launcher_path, pin_path, launcher_sha256, pin_sha256):
    require(isinstance(inventory, list) and inventory, f"{where} inventory must be a non-empty list")
    seen, files = set(), {}
    for entry in inventory:
        check_keys(entry, ("path", "type", "mode", "size", "sha256"), f"{where} inventory entry")
        path = entry["path"]
        require(safe_path(path), f"{where} has an unsafe path: {path!r}")
        require(path not in seen, f"{where} repeats path {path!r}")
        seen.add(path)
        if entry["type"] == "directory":
            require(entry["mode"] == "0755" and entry["size"] is None and entry["sha256"] is None,
                    f"{where} directory {path!r} must have mode 0755 and null size/digest")
        else:
            require(entry["type"] == "file", f"{where} entry {path!r} has unsupported type {entry['type']!r}")
            require(entry["mode"] in ("0644", "0755"), f"{where} file {path!r} has mode {entry['mode']!r}")
            require(type(entry["size"]) is int and entry["size"] >= 0, f"{where} file {path!r} lacks a size")
            require(is_hex(entry["sha256"], HEX64), f"{where} file {path!r} lacks a digest")
            files[path] = entry
    for path in seen:
        parent = path.rsplit("/", 1)[0] if "/" in path else None
        require(parent is None or (parent in seen and parent not in files),
                f"{where} entry {path!r} lacks a listed parent directory")
    names = [e["path"] + ("/" if e["type"] == "directory" else "") for e in inventory]
    require(names == sorted(names, key=lambda n: n.encode("utf-8")), f"{where} inventory is not in archive order")
    require(launcher_path in files and files[launcher_path]["mode"] == "0755"
            and files[launcher_path]["sha256"] == launcher_sha256,
            f"{where} launcher entry is missing, not executable, or differs")
    require(all(e["mode"] == "0644" for p, e in files.items() if p != launcher_path),
            f"{where} has an executable entry other than its launcher")
    require(pin_path in files and files[pin_path]["sha256"] == pin_sha256, f"{where} pin entry differs")
    return files


def validate_manifest(manifest):
    """Check a parsed manifest's structure and cross-bindings; raise Refusal."""
    check_keys(manifest, (
        "schema", "repository", "procedure_revision", "candidate_commit", "divergence_record_sha256",
        "incorporated_baseline_sha256", "latest_observation_sha256", "allocation", "build", "profile",
        "runtime", "assets", "packages", "catalog", "publication"), "manifest")
    require(manifest["schema"] == MANIFEST_SCHEMA, "unsupported manifest schema")
    require(manifest["repository"] == REPOSITORY, "manifest names another repository")
    for key in ("procedure_revision", "candidate_commit"):
        require(is_hex(manifest[key], HEX40), f"{key} must be a full commit ID")
    for key in ("divergence_record_sha256", "incorporated_baseline_sha256"):
        require(is_hex(manifest[key], HEX64), f"{key} must be a SHA-256 digest")
    latest = manifest["latest_observation_sha256"]
    require(latest is None or is_hex(latest, HEX64), "latest_observation_sha256 must be a digest or null")

    allocation = manifest["allocation"]
    check_keys(allocation, ("synthetic", "numeric_version", "full_version", "inventory_sha256",
                            "allocation_receipt_sha256", "routes"), "allocation")
    version = parse_version(allocation["full_version"])
    full_version = version.group(0)
    synthetic = allocation["synthetic"]
    require(type(synthetic) is bool, "allocation.synthetic must be a boolean")
    require(synthetic == (version.group("synthetic") is not None),
            "allocation.synthetic disagrees with the full version")
    require(allocation["numeric_version"] == version.group("numeric"), "numeric_version disagrees with full_version")
    if synthetic:
        require(allocation["allocation_receipt_sha256"] is None and allocation["inventory_sha256"] is None,
                "a synthetic manifest binds no allocation receipt or inventory")
    else:
        require(is_hex(allocation["allocation_receipt_sha256"], HEX64)
                and is_hex(allocation["inventory_sha256"], HEX64),
                "a real manifest binds its allocation receipt and inventory digests")
    routes = check_routes(allocation["routes"], full_version, synthetic, "allocation")

    build = manifest["build"]
    check_keys(build, ("builder_revision", "toolchain", "locked_inputs", "runtime_inputs", "reproduction"), "build")
    require(is_hex(build["builder_revision"], HEX40), "builder_revision must be a full commit ID")
    require(manifest["procedure_revision"] == build["builder_revision"],
            "procedure_revision differs from build.builder_revision")
    toolchain = build["toolchain"]
    check_keys(toolchain, TOOLCHAIN_KEYS, "toolchain")
    require(all(isinstance(value, str) for value in toolchain.values()), "toolchain values must be strings")
    require(toolchain["target"] == TARGET, "toolchain must record the x86_64 target")
    require(toolchain["host"] == toolchain["target"], "toolchain host differs from the target")
    for tool in ("rustc", "cargo"):
        release = toolchain[tool].split()
        require(len(release) >= 2 and release[0] == tool and release[1] == toolchain["channel"],
                f"toolchain channel disagrees with the {tool} release")
    locked = build["locked_inputs"]
    check_keys(locked, ("source_tree", "cargo_lock_sha256", "construction_inputs_sha256",
                        "launcher_template_sha256"), "locked_inputs")
    require(is_hex(locked["source_tree"], HEX40), "source_tree must be a tree ID")
    for key in ("cargo_lock_sha256", "construction_inputs_sha256", "launcher_template_sha256"):
        require(is_hex(locked[key], HEX64), f"{key} must be a digest")
    runtime_inputs = build["runtime_inputs"]
    check_keys(runtime_inputs, RUNTIME_INPUT_KEYS, "runtime_inputs")
    require(isinstance(runtime_inputs["elf_interpreter"], str) and runtime_inputs["elf_interpreter"],
            "runtime_inputs elf_interpreter must be a string")
    needed = runtime_inputs["needed_libraries"]
    require(isinstance(needed, list) and all(isinstance(name, str) for name in needed),
            "runtime_inputs needed_libraries must be a list of strings")
    glibc = runtime_inputs["minimum_glibc"]
    require(glibc is None or isinstance(glibc, str), "runtime_inputs minimum_glibc must be a string or null")
    reproduction = build["reproduction"]
    check_keys(reproduction, REPRODUCTION_KEYS, "reproduction")
    commands = reproduction["commands"]
    require(isinstance(commands, list) and commands
            and all(isinstance(command, list) and command and all(isinstance(arg, str) and arg for arg in command)
                    for command in commands),
            "reproduction commands must be a non-empty list of non-empty lists of non-empty strings")
    environment = reproduction["environment"]
    require(isinstance(environment, dict) and environment
            and all(isinstance(name, str) and name and isinstance(value, str) for name, value in environment.items()),
            "reproduction environment must be a non-empty object of non-empty names and string values")
    for key in ("source", "equivalence"):
        require(isinstance(reproduction[key], str) and reproduction[key], f"reproduction {key} must be a non-empty string")
    check_keys(reproduction["host_tools"], ("cc", "ld"), "reproduction host_tools")
    for name, tool in reproduction["host_tools"].items():
        require(isinstance(tool, dict) and set(tool) == {"version", "sha256"} and isinstance(tool["version"], str)
                and is_hex(tool["sha256"], HEX64), f"host tool {name} must record a version string and a SHA-256")

    profile = manifest["profile"]
    check_keys(profile, ("architecture", "session", "compositor", "claims", "limits"), "profile")
    require((profile["architecture"], profile["session"], profile["compositor"]) == ("x86_64", "wayland", "KDE KWin"),
            "profile must be KDE KWin Wayland on x86_64")
    for key in ("claims", "limits"):
        values = profile[key]
        require(isinstance(values, list) and values and all(isinstance(v, str) and v for v in values),
                f"profile {key} must be a non-empty list of non-empty strings")

    runtime = manifest["runtime"]
    check_keys(runtime, ("name", "reported_version", "size", "sha256", "asset"), "runtime")
    require(runtime["name"] == RUNTIME_NAME, "unexpected runtime name")
    require(runtime["reported_version"] == full_version, "runtime reported version differs from full version")
    require(type(runtime["size"]) is int and runtime["size"] > 0, "runtime size must be positive")
    require(is_hex(runtime["sha256"], HEX64), "runtime sha256 must be a digest")
    check_keys(runtime["asset"], ("repository", "tag", "name", "download_url"), "runtime.asset")
    require(runtime["asset"] == {"repository": REPOSITORY, "tag": tag_for(full_version), "name": RUNTIME_ASSET,
                                 "download_url": runtime_url(full_version)},
            "runtime asset identity differs from the fork release asset for this version")

    names = asset_names(full_version, routes)
    assets = manifest["assets"]
    require(isinstance(assets, list), "assets must be a list")
    by_role = {}
    for asset in assets:
        check_keys(asset, ("name", "role", "size", "sha256"), "asset")
        require(isinstance(asset["role"], str) and asset["role"] in names and asset["role"] not in by_role,
                f"unexpected or repeated asset role {asset['role']!r}")
        require(asset["name"] == names[asset["role"]], f"asset {asset['name']!r} has the wrong name for its role")
        require(type(asset["size"]) is int and asset["size"] > 0 and is_hex(asset["sha256"], HEX64),
                f"asset {asset['name']!r} lacks a size or digest")
        by_role[asset["role"]] = asset
    expected_roles = ("runtime, account ZIP, and catalog package" if "account_zip" in routes
                      else "runtime and catalog package")
    require(set(by_role) == set(names), f"assets must list the {expected_roles}")
    require([a["name"] for a in assets] == sorted(a["name"] for a in assets), "assets are not sorted by name")
    require((by_role["runtime"]["sha256"], by_role["runtime"]["size"]) == (runtime["sha256"], runtime["size"]),
            "runtime asset differs from the runtime record")

    packages = manifest["packages"]
    check_keys(packages, routes, "packages")
    prefixes = {"account_zip": "", "catalog": f"{CATALOG_PLUGIN_ROOT}/"}
    launchers, pins = set(), set()
    for role in routes:
        prefix = prefixes[role]
        package = packages[role]
        check_keys(package, ("asset", "sha256", "full_version", "launcher_path", "launcher_sha256", "runtime_sha256",
                             "pin_path", "pin_sha256", "archive", "executables", "inventory"), f"package {role}")
        require(package["asset"] == names[role] and package["sha256"] == by_role[role]["sha256"],
                f"package {role} differs from its asset")
        require(package["full_version"] == full_version, f"package {role} full version differs")
        require(package["runtime_sha256"] == runtime["sha256"], f"package {role} binds another runtime")
        require(package["launcher_path"] == prefix + LAUNCHER_PATH and package["pin_path"] == prefix + PIN_PATH,
                f"package {role} has unexpected launcher or pin paths")
        require(package["executables"] == [package["launcher_path"]], f"package {role} declares other executables")
        require(package["archive"] == ARCHIVE_POLICY, f"package {role} declares another archive policy")
        for key in ("launcher_sha256", "pin_sha256"):
            require(is_hex(package[key], HEX64), f"package {role} {key} must be a digest")
        files = check_inventory(package["inventory"], f"package {role}", package["launcher_path"],
                                package["pin_path"], package["launcher_sha256"], package["pin_sha256"])
        if role == "catalog":
            require(MARKETPLACE_PATH in files, "catalog package lacks its marketplace")
        launchers.add(package["launcher_sha256"])
        pins.add(package["pin_sha256"])
    require(len(launchers) == 1 and len(pins) == 1, "both packages must bundle the same launcher and pin")
    require(pins == {sha256_bytes(pin_record(full_version, runtime["sha256"]))},
            "bundled pin does not bind the runtime digest")
    if "account_zip" in routes:
        account = {e["path"]: e for e in packages["account_zip"]["inventory"]}
        plugin = {e["path"][len(CATALOG_PLUGIN_ROOT) + 1:]: e for e in packages["catalog"]["inventory"]
                  if e["path"].startswith(CATALOG_PLUGIN_ROOT + "/")}
        require({p: {**e, "path": p} for p, e in account.items()} == {p: {**e, "path": p} for p, e in plugin.items()},
                "catalog plugin content differs from the account ZIP content")

    catalog = manifest["catalog"]
    check_keys(catalog, ("repository", "commit", "tree", "path", "stable_ref"), "catalog")
    require(catalog["repository"] == REPOSITORY and catalog["path"] == MARKETPLACE_PATH
            and catalog["stable_ref"] == STABLE_REF, "catalog identity differs")
    require(is_hex(catalog["commit"], HEX40) and is_hex(catalog["tree"], HEX40), "catalog needs commit and tree IDs")

    publication = manifest["publication"]
    check_keys(publication, ("repository", "tag_ref", "source_commit", *PUBLICATION_IDENTITIES), "publication")
    require(publication["repository"] == REPOSITORY, "publication names another repository")
    require(publication["tag_ref"] == f"refs/tags/{tag_for(full_version)}", "tag_ref differs from the full version")
    require(publication["source_commit"] == manifest["candidate_commit"], "publication source is not the candidate")
    check_publication_identities(publication, "publication")
    # A lightweight tag ref names the source commit itself; an annotated tag is an object of its own.
    if publication["tag_object_type"] == "commit":
        require(publication["tag_object"] == publication["source_commit"],
                "publication tag object of type commit must be the source commit")
    elif publication["tag_object_type"] == "tag":
        require(publication["tag_object"] != publication["source_commit"],
                "publication tag object of type tag cannot be the source commit")
    if synthetic:
        require(all(publication[key] is None for key in PUBLICATION_IDENTITIES),
                "a synthetic manifest has no tag object or release ID")


def zip_inventory(path):
    """Read an archive and describe it exactly as an inventory would."""
    entries, data = [], {}
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        # These policy checks give specific diagnostics; verify_outputs enforces the
        # policy by comparing the archive with the canonical zip_bytes encoding.
        require(len(names) == len(set(names)), f"{path.name} repeats an entry")
        for info in archive.infolist():
            require(not info.flag_bits & 0x1, f"{path.name} entry {info.filename!r} is encrypted")
        for info in archive.infolist():
            directory = info.filename.endswith("/")
            name = info.filename[:-1] if directory else info.filename
            mode = info.external_attr >> 16
            require(info.date_time == ZIP_EPOCH and info.compress_type == zipfile.ZIP_STORED
                    and info.create_system == 3 and not info.extra,
                    f"{path.name} entry {info.filename!r} departs from the archive policy")
            require(stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode),
                    f"{path.name} entry {info.filename!r} has an unsupported type")
            body = archive.read(info) if not directory else None
            entries.append({
                "path": name,
                "type": "directory" if directory else "file",
                "mode": format(stat.S_IMODE(mode), "04o"),
                "size": None if directory else len(body),
                "sha256": None if directory else sha256_bytes(body),
            })
            if body is not None:
                data[name] = body
    return entries, data


def verify_outputs(manifest, output):
    """Check constructed files against a validated manifest; raise Refusal."""
    # Resolve first: the bundle path is used from another working directory below.
    output = Path(output).resolve()
    require(output.is_dir(), f"outputs directory does not exist: {output}")
    full_version = manifest["allocation"]["full_version"]
    for asset in manifest["assets"]:
        path = output / asset["name"]
        require(path.is_file() and not path.is_symlink(), f"missing asset {asset['name']}")
        require(path.stat().st_size == asset["size"] and sha256_file(path) == asset["sha256"],
                f"asset {asset['name']} differs from the manifest")
    runtime = output / manifest["runtime"]["asset"]["name"]
    require(os.access(runtime, os.X_OK), "runtime asset is not executable")
    launcher_expected = None
    for role, package in manifest["packages"].items():
        archive = output / package["asset"]
        entries, data = zip_inventory(archive)
        require(entries == package["inventory"], f"package {role} contents differ from its inventory")
        # The central directory alone can hide local entries, prefixes, and comments
        # that streaming readers see; only the canonical encoding is accepted.
        require(zip_bytes(package["inventory"], data) == archive.read_bytes(),
                f"package {role} is not the canonical archive of its inventory")
        launcher = data[package["launcher_path"]]
        pin = data[package["pin_path"]]
        require(pin == pin_record(full_version, manifest["runtime"]["sha256"]), f"package {role} pin record differs")
        # The launcher must be the reviewed template rendered for this version, byte for byte.
        template = unrender_launcher(launcher, full_version, f"package {role}")
        require(sha256_bytes(template) == manifest["build"]["locked_inputs"]["launcher_template_sha256"],
                f"package {role} launcher is not the launcher template rendered for {full_version}")
        launcher_expected = launcher_expected or launcher
        require(launcher == launcher_expected, "packages carry different launchers")
        directories = [entry["path"] for entry in entries if entry["type"] == "directory"]
        check_package_content(data, directories, full_version, f"package {role}",
                              package["launcher_path"][:-len(LAUNCHER_PATH)])
    bundle = output / catalog_bundle_name(full_version)
    require(bundle.is_file() and not bundle.is_symlink(), "missing catalog bundle")
    allowed = {asset["name"] for asset in manifest["assets"]} | {bundle.name} | MANIFEST_FILES
    unexpected = sorted(entry.name for entry in output.iterdir() if entry.name not in allowed)
    require(not unexpected, f"unit directory holds unexpected entries: {unexpected}")
    for name in sorted(MANIFEST_FILES):
        path = output / name
        if path.exists() or path.is_symlink():
            require(path.is_file() and not path.is_symlink(), f"unit entry {name} is not a regular file")
    with tempfile.TemporaryDirectory(prefix="cul-catalog-verify-") as scratch:
        scratch = Path(scratch)
        env = isolated_git_env(scratch)
        repo = scratch / "repo.git"
        run(["git", "init", "--quiet", "--bare", str(repo)], env=env)
        run(["git", "-C", str(repo), "fetch", "--quiet", str(bundle), "refs/heads/catalog:refs/heads/catalog"], env=env)
        commit = git_text(repo, "rev-parse", "refs/heads/catalog", env=env)
        catalog = manifest["catalog"]
        require(commit == catalog["commit"], "catalog bundle holds another commit")
        require(git_text(repo, "rev-parse", f"{commit}^{{tree}}", env=env) == catalog["tree"],
                "catalog commit holds another tree")
        require(git_text(repo, "rev-list", "--parents", "-n", "1", commit, env=env) == commit,
                "catalog commit must be parentless")
        listing = git(repo, "ls-tree", "-r", "-t", "-z", commit, env=env).split(b"\0")
        tree = {}
        for line in filter(None, listing):
            meta, path = line.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            tree[path.decode("utf-8")] = (mode, kind, oid)
        expected = {}
        for entry in manifest["packages"]["catalog"]["inventory"]:
            if entry["type"] == "directory":
                expected[entry["path"]] = ("040000", "tree")
            else:
                expected[entry["path"]] = ("100755" if entry["mode"] == "0755" else "100644", "blob")
        require({p: v[:2] for p, v in tree.items()} == expected, "catalog commit tree differs from its inventory")
        for path, (_, kind, oid) in tree.items():
            if kind == "blob":
                body = git(repo, "cat-file", "blob", oid, env=env)
                entry = next(e for e in manifest["packages"]["catalog"]["inventory"] if e["path"] == path)
                require(sha256_bytes(body) == entry["sha256"], f"catalog commit blob {path} differs")


def check_publication_state(manifest, path):
    """Refuse a validated manifest whose tag and release identities differ from a passing observation."""
    observed = publication_state(path, manifest["allocation"]["full_version"])
    differing = [key for key in PUBLICATION_IDENTITIES if manifest["publication"][key] != observed[key]]
    require(not differing, f"manifest publication {differing} differ from the observed publication state {observed}")


def validate(args):
    # Every failure is a rejection: unreadable or malformed inputs refuse too, never as a traceback.
    try:
        manifest, data = load_json_file(args.manifest, "release manifest")
        validate_manifest(manifest)
        # An empty path is a path, not an absent flag, so the check runs rather than being skipped. An empty
        # --outputs names the working directory; an empty --publication-state cannot be read and refuses.
        if args.publication_state is not None:
            check_publication_state(manifest, args.publication_state)
        if args.outputs is not None:
            verify_outputs(manifest, args.outputs)
    except Refusal:
        raise
    except Exception as error:
        raise Refusal(f"cannot validate the inputs: {type(error).__name__}: {error}") from None
    print(json.dumps({
        "status": "valid",
        "manifest_sha256": sha256_bytes(data),
        "synthetic": manifest["allocation"]["synthetic"],
        "full_version": manifest["allocation"]["full_version"],
        "outputs_verified": args.outputs is not None,
        "publication_state_checked": args.publication_state is not None,
    }, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("construct", help="build and package one release unit")
    build.add_argument("--source-repo", default=str(BUILDER_DIR.parent.parent))
    build.add_argument("--candidate", required=True, help="full 40-hex candidate commit")
    build.add_argument("--full-version", required=True)
    build.add_argument("--baseline", required=True, help="incorporated-baseline record")
    mode = build.add_mutually_exclusive_group(required=True)
    mode.add_argument("--synthetic", action="store_true", help="exercise construction; allocates nothing")
    mode.add_argument("--allocation-receipt", help="passing allocation receipt for a real version")
    build.add_argument("--publication-state",
                       help="passing publication-state record showing no tag or release yet (real constructions)")
    build.add_argument("--latest-observation", help="retained upstream-release-input record (comparison only)")
    build.add_argument("--output", required=True)
    build.set_defaults(handler=construct)
    check = commands.add_parser("validate", help="validate a manifest and, optionally, its outputs")
    check.add_argument("manifest")
    check.add_argument("--outputs", help="directory holding the constructed assets and catalog bundle")
    check.add_argument("--publication-state",
                       help="passing publication-state record whose tag and release identities the manifest must bind")
    check.set_defaults(handler=validate)
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except Refusal as refusal:
        print(f"fork-release: refused: {refusal}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
