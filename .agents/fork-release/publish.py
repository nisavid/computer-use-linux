#!/usr/bin/env python3
"""Stage, publish, and promote a computer-use-linux fork release unit.

`stage` creates or reconciles one draft release for a constructed, reviewed
release unit and uploads only its missing assets. `publish` publishes that
existing draft unchanged, with GitHub latest selection off. `promote` moves
`refs/heads/latest-stable` by a fast-forward from its authorized preimage to a
commit that holds the unit's catalog tree. `check` validates a unit and an
operation's receipts without a token or a write; `observe` reads the release,
tag, and assets back without writing.

The write operations run only in the dispatched fork-release-publish.yml
workflow. Each validates the unit with the builder in this directory and
checks the repository, source, workflow files, version, tag, assets, release
state, destination, and receipts before its first write, reads every write
back, and never repeats a write whose outcome is unknown.
docs/agents/release-unit.md (Publisher) defines the interface;
docs/agents/release-preparation.md, the procedure.
"""

import argparse
import base64
import datetime
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import typing
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PUBLISHER_DIR = Path(__file__).resolve().parent
PUBLISHER_FILES = ("build.py", "publish.py")


def load_builder():
    spec = importlib.util.spec_from_file_location("fork_release_build", PUBLISHER_DIR / "build.py")
    assert spec is not None and spec.loader is not None, "build.py must sit beside the publisher"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The builder owns the release unit's shared names and record shapes; the publisher binds them.
BUILDER = load_builder()
REPOSITORY = BUILDER.REPOSITORY
RECEIPT_SCHEMA = BUILDER.RECEIPT_SCHEMA
PUBLICATION_STATE_SCHEMA = BUILDER.PUBLICATION_STATE_SCHEMA
PUBLICATION_IDENTITIES = BUILDER.PUBLICATION_IDENTITIES
STABLE_REF = BUILDER.STABLE_REF
HEX40, HEX64 = BUILDER.HEX40, BUILDER.HEX64
sha256_bytes = BUILDER.sha256_bytes
tag_for = BUILDER.tag_for

RECEIPT_KEYS = ("schema", "kind", "status", "manifest_sha256", "procedure_revision", "invocation", "observed_at",
                "evidence", "prerequisite_receipts", "identities", "observations", "limitations", "next_action")
STATUSES = ("pass", "fail", "refused", "unknown")
# The receipts that qualify a release unit (as opposed to constructing it or recording the publisher's own effects).
QUALIFICATION_KINDS = ("native", "route", "public-download")
# Receipts produced outside the publisher that must carry non-empty observations.
OBSERVED_KINDS = ("construction", *QUALIFICATION_KINDS)
# Independently enforced allowed route declarations in allocation.routes; catalog is always required.
DECLARED_ROUTE_SETS = (frozenset({"catalog"}), frozenset({"account_zip", "catalog"}))
MANIFEST_NAME = "release-manifest.json"
WORKFLOW_PATH = ".github/workflows/fork-release-publish.yml"
WORKFLOW_REF = f"{REPOSITORY}/{WORKFLOW_PATH}@refs/heads/main"
WORKFLOWS_DIR = ".github/workflows"
# The workflow token cannot create or update a release, tag, or ref whose commit changes a workflow file. `stage`
# refuses a difference in the prologue; `publish` refuses it just before its one write, so a readback of an
# earlier publication is never blocked by a later workflow change on main.
WORKFLOW_GUARDED = ("stage",)
# A promotion commit may not carry this directory: that is the one way the token restriction could reach promote.
CATALOG_FORBIDDEN_DIR = WORKFLOWS_DIR
DEFAULT_API = "https://api.github.com"
DEFAULT_UPLOADS = "https://uploads.github.com"
DEFAULT_DOWNLOADS = "https://github.com"
USER_AGENT = "computer-use-linux-fork-release-publisher"
# In API and upload requests, the value of GITHUB_TOKEN goes only over HTTPS to GitHub's own API and upload hosts;
# every other host, such as a loopback test stub (`check_url`, `check_context`), gets this fixed placeholder instead.
# A public download, and a redirect to another host, carry none; `promote` gives Git the token only for github.com.
GITHUB_TOKEN_ORIGINS = {(urllib.parse.urlsplit(url).scheme, urllib.parse.urlsplit(url).hostname)
                        for url in (DEFAULT_API, DEFAULT_UPLOADS)}
PLACEHOLDER_TOKEN = "fixture-token"
CONTENT_TYPES = {"runtime": "application/octet-stream", "account_zip": "application/zip", "catalog": "application/zip"}
EXIT = {"pass": 0, "refused": 2, "fail": 3, "unknown": 4}
READBACK_ATTEMPTS = 5
READBACK_DELAY = 2.0
PAGE_LIMIT = 100  # the most pages of 100 items a listing may span
MAX_RECEIPT_BYTES = 256 * 1024


class Stop(Exception):
    """End the operation with a receipt status; nothing further may be written in this run.

    `message` and `next_action` are built only from fixed text and values the publisher validated. `detail` holds
    outside text (a provider response body, a command's stderr, the builder's diagnostics) for a local operator's
    terminal only; no receipt or Actions log holds it.
    """

    def __init__(self, status, message, next_action, detail=None):
        super().__init__(message)
        self.status = status
        self.next_action = next_action
        self.detail = detail
        self.change: tuple | None = None  # a refused asset read's change and the approved assets it listed


def refuse(message, next_action="Correct the input or the destination state, then run the operation again.",
           detail=None) -> typing.NoReturn:
    raise Stop("refused", message, next_action, detail)


def require(condition, message, next_action=None):
    if not condition:
        refuse(message, *([next_action] if next_action else []))


class UnknownOutcome(Exception):
    """A write was sent and its result is unknown: read the destination back; never send it again."""


class ApiError(Exception):
    """A read failed, or the provider rejected a write; the body stays out of the message."""

    def __init__(self, method, label, status=None, body=b"", unit="HTTP", reason=None):
        # `reason` is fixed text that stands in for the status: a request ended without one, or the client refused an
        # answer whose status it accepted.
        super().__init__(f"{method} {label} returned {reason or f'{unit} {status}'}")
        self.status = status
        self.detail = body[:300].decode("utf-8", "replace") if isinstance(body, bytes) else str(body)[:300]


class Interrupted(BaseException):
    """The run received SIGTERM (an Actions cancellation or timeout)."""


class Boundary:
    """The run's signal boundary, the handler for SIGTERM and SIGINT.

    The first signal before the outcome is decided sets `signum`, and it stays set whether or not the exception raised
    for it reaches a handler (a finalizer or a callback can swallow it): `finish` then never lets the run pass, and
    `check`, which `Record.write` runs before every write, sends no further write. The boundary raises at
    most once per run, and never once the outcome is decided, so no second signal can keep `finish` from writing the
    receipt.
    """

    def __init__(self):
        self.signum, self.decided = None, False

    def __call__(self, signum, frame):
        if self.signum is None and not self.decided:
            self.signum = signum
            raise self.exception()

    def exception(self):
        return Interrupted() if self.signum == signal.SIGTERM else KeyboardInterrupt()

    def check(self):
        """Before a write: a signal whose exception was swallowed still stops the run."""
        if self.signum is not None and not self.decided:
            raise self.exception()

    def decide(self):
        self.decided = True


def check_boundary():
    """Raise the signal the run's boundary recorded and its exception swallowed, outside a write too: `readback` calls
    this before each wait, so that a cancelled run does not read on until it is killed before its receipt."""
    handler = signal.getsignal(signal.SIGTERM)
    if isinstance(handler, Boundary):
        handler.check()




def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def strict_json(data, what):
    try:
        return BUILDER.load_json_bytes(data, what)
    except BUILDER.Refusal:
        refuse(f"{what} is not valid UTF-8 JSON without repeated keys")


# --------------------------------------------------------------------------
# Public-safe records
#
# The repository is public, and so are its workflow logs and artifacts. The publisher builds every string of a
# receipt it writes only from fixed text and values it validated: versions, digests, commit and object IDs, numeric
# release and asset IDs, approved asset names, statuses, and its own request paths. Outside text (a provider response
# body or reason phrase, a redirect location, a provider field it has not validated, an exception's text, a
# command's output or stderr, the builder's diagnostics, an input receipt's free text, an argument, or an
# environment value) never reaches a receipt or what the publisher prints in Actions: the publisher validates the
# value, replaces it with a fixed code, or keeps it as local detail (`Stop.detail`) for a local terminal only.
#
# The shape checks below are a second line of defence, for the receipts a workflow reads and for every receipt the
# publisher writes (which pass through `redact`). They match only the listed shapes: they hold every string to
# printable ASCII and refuse absolute and home-relative paths, other URLs, email addresses, and the listed credential
# shapes, but a relative path and a credential of another shape (`token=...`, `password: ...`) pass them. A URL of
# this repository is exempt only from the path and other-URL checks: its text is still checked for email addresses
# and credentials. No receipt the publisher writes holds a URL (its messages name request paths only), so a
# repository URL may carry a path and nothing else: any query, fragment, or `@` (userinfo included) is refused, with
# no allow-list of query shapes.

# A URL of this repository: the bare repository URL, optionally with `.git`, then either a path, query, fragment, or
# `@` (the last three refused below), or only sentence punctuation before the end or a space. A longer repository
# name (`-other`, `.example.com`, `.git.x`) does not match, so it stays a URL outside this repository.
PUBLIC_URL = re.compile(r"https://(?:github\.com|api\.github\.com/repos|uploads\.github\.com/repos)/"
                        + re.escape(REPOSITORY) + r"(?:\.git)?(?:[/?#@][\x21-\x7e]*|[.,)\"';:]*(?=$|\s))")
# A URL with userinfo (`scheme://user@host`), for any scheme and host.
USERINFO_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s]*@")
# (reason, pattern, whether a URL of this repository exempts its own text)
UNSAFE_TEXT = (
    ("a filesystem path", re.compile(r"(?:^|[\s'\"(\[{=,;:])~?/[A-Za-z0-9._-]"), True),
    ("a URL outside this repository", re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://"), True),
    ("an email address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"), False),
    ("a credential", re.compile(r"gh[pousr]_[A-Za-z0-9]{8,}|github_pat_|bearer(?:\s|%20|\+)|x-access-token|"
                                r"authorization:|-----begin", re.IGNORECASE), False),
)


def unsafe_reason(text, limit=1000):
    """Return why a string is not public-safe, or None."""
    if len(text) > limit:
        return f"a string longer than {limit} characters"
    if any(not (" " <= character <= "~") or character == "\\" for character in text):
        return "a control, non-ASCII, or backslash character"
    # A repository URL carries a path only: a `?`, `#`, or `@` anywhere after the repository name is refused.
    if USERINFO_URL.search(text) or any(set(url.group()) & set("?#@") for url in PUBLIC_URL.finditer(text)):
        return "a URL with a query, a fragment, or an @ sign"
    stripped = PUBLIC_URL.sub("", text)
    for reason, pattern, url_exempt in UNSAFE_TEXT:
        if pattern.search(stripped if url_exempt else text):
            return reason
    return None


def public_findings(value, where="$"):
    """Yield (location, reason) for every value of a JSON record that is not public-safe."""
    if isinstance(value, dict):
        for key, item in value.items():
            reason = unsafe_reason(key, 100) if isinstance(key, str) else "a non-string key"
            if reason:
                yield f"{where} key", reason
            yield from public_findings(item, f"{where}.{key}" if not reason else f"{where}.<key>")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from public_findings(item, f"{where}[{index}]")
    elif isinstance(value, str):
        reason = unsafe_reason(value)
        if reason:
            yield where, reason
    elif value is not None and not isinstance(value, (bool, int, float)):
        yield where, "a value that is not JSON"


def redact(value) -> typing.Any:
    """Replace every string that is not public-safe; the publisher's own receipts pass through this."""
    if isinstance(value, dict):
        return {(key if not unsafe_reason(key, 100) else f"withheld-{index}"): redact(item)
                for index, (key, item) in enumerate(value.items())}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str) and unsafe_reason(value):
        return "withheld: not public-safe"
    return value


# Validated values: what a receipt may hold of a value from outside the publisher.
# The fixed code a receipt holds in place of an argument or environment value it does not expect.
UNRECOGNIZED = "unrecognized"
RUN_NUMBER = re.compile(r"[0-9]{1,20}")
WORKFLOW_ENVIRONMENT = {
    "GITHUB_WORKFLOW_REF": lambda value: value == WORKFLOW_REF,
    "GITHUB_RUN_ID": lambda value: RUN_NUMBER.fullmatch(value) is not None,
    "GITHUB_RUN_ATTEMPT": lambda value: RUN_NUMBER.fullmatch(value) is not None,
    "GITHUB_SHA": lambda value: HEX40.fullmatch(value) is not None,
    "GITHUB_REF": lambda value: value == "refs/heads/main",
}


def workflow_invocation():
    """The workflow run's identity: each expected value as it is, any other as the fixed code."""
    return {key.lower(): os.environ[key] if valid(os.environ[key]) else UNRECOGNIZED
            for key, valid in WORKFLOW_ENVIRONMENT.items() if key in os.environ}


def api_id(value):
    """A provider's release or asset ID: a positive integer, else None."""
    return value if type(value) is int and value > 0 else None


def tag_identity_valid(object_id, object_type):
    """Whether a tag's object is named as the publisher records one: a full object ID and the type tag or commit."""
    return object_type in ("tag", "commit") and BUILDER.is_hex(object_id, HEX40)


def object_id(text, what):
    """Return the full object ID a Git command printed; refuse anything else without repeating it."""
    if not isinstance(text, str) or HEX40.fullmatch(text) is None:
        refuse(f"{what} printed no full object ID", "Check the checkout and the Git remote, then run again.")
    return text


# --------------------------------------------------------------------------
# The procedure that runs


def run(command, what, *, env=None):
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        refuse(f"{what} failed (exit {result.returncode})", detail=result.stderr.decode("utf-8", "replace").strip())
    return result.stdout.decode("utf-8", "replace").strip()


# What `git rev-parse --local-env-vars` lists. A hook or wrapper that exports them would point `git -C` at another
# repository, so the publisher's Git calls on its own checkout run without them.
GIT_LOCATION = ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG", "GIT_CONFIG_COUNT",
                "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE",
                "GIT_NO_REPLACE_OBJECTS", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX", "GIT_REPLACE_REF_BASE",
                "GIT_SHALLOW_FILE", "GIT_WORK_TREE")


def checkout_env():
    """The environment of the publisher's Git calls on its own checkout: no location variable, and no replacement
    objects, so Git reads each commit's own tree, as the builder does."""
    return {**{key: value for key, value in os.environ.items() if key not in GIT_LOCATION},
            "GIT_NO_REPLACE_OBJECTS": "1"}


def repository_top():
    return run(["git", "-C", str(PUBLISHER_DIR), "rev-parse", "--show-toplevel"], "locating the checkout",
               env=checkout_env())


def publisher_identity():
    """Return the clean revision the publisher and builder are committed at."""
    top = repository_top()
    revision = object_id(run(["git", "-C", top, "rev-parse", "--verify", "HEAD^{commit}"],
                             "reading the checkout revision", env=checkout_env()), "reading the checkout revision")
    for name in PUBLISHER_FILES:
        path = (PUBLISHER_DIR / name).relative_to(top).as_posix()
        committed = subprocess.run(["git", "-C", top, "cat-file", "blob", f"{revision}:{path}"], env=checkout_env(),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        require((PUBLISHER_DIR / name).read_bytes() == committed,
                f"publisher file {path} differs from revision {revision}; run only committed, reviewed source")
    return revision


def workflows_tree(top, commit):
    result = subprocess.run(["git", "-C", top, "rev-parse", "--verify", "--quiet", f"{commit}:{WORKFLOWS_DIR}"],
                            env=checkout_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tree = result.stdout.decode("utf-8", "replace").strip()
    return object_id(tree, f"reading the {WORKFLOWS_DIR} tree") if tree else None


def check_workflows(candidate, revision, operation):
    """Compare the candidate's workflow files with the dispatched revision's.

    `stage` refuses a difference here: every stage run may create or upload. `publish` records it here and refuses
    only before its write (`require_workflows_match`). `promote` pushes only a catalog-tree commit, so it records
    the comparison as an observation (and guards the catalog tree).
    """
    top = repository_top()
    base = os.environ.get("GITHUB_SHA") or revision
    require(HEX40.fullmatch(base or "") is not None, "GITHUB_SHA is not a full commit ID")
    for commit, what in ((candidate, "the candidate"), (base, "the dispatched revision")):
        present = subprocess.run(["git", "-C", top, "cat-file", "-e", f"{commit}^{{commit}}"], env=checkout_env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0
        require(present, f"{what} {commit} is not in this checkout",
                "Fetch the repository's branches (the workflow checks out full history), then run again.")
    trees = {"candidate": workflows_tree(top, candidate), "dispatched": workflows_tree(top, base)}
    workflows = {"dispatched_revision": base, "workflows_tree": trees["candidate"],
                 "workflows_match": trees["candidate"] == trees["dispatched"]}
    if operation in WORKFLOW_GUARDED:
        require_workflows_match(workflows, candidate)
    return workflows


WORKFLOWS_DIFFER = ("Cut a new candidate from main and requalify it. The workflow token cannot create or update a "
                    "release whose target changes a workflow file.")


def require_workflows_match(workflows, candidate):
    """Refuse a write at a candidate whose workflow files differ from the dispatched revision's."""
    if not workflows["workflows_match"]:
        # The remedy never changes main's workflow files: they hold the publisher's own workflow.
        refuse(f"the candidate {candidate} carries other {WORKFLOWS_DIR} files than the dispatched revision "
               f"{workflows['dispatched_revision']}", WORKFLOWS_DIFFER)


def loopback(url):
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_context(args):
    """Write operations run only in the dispatched workflow on main; a loopback test stub is exempt.

    For `promote` the exemption also needs an absolute local --git-remote: the default remote is the repository.
    """
    local_git = args.command != "promote" or (bool(args.git_remote) and Path(args.git_remote).is_absolute()
                                              and "://" not in args.git_remote)
    if local_git and all(loopback(url) for url in (args.api_url, args.uploads_url, args.download_base)):
        return
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_WORKFLOW_REF") == WORKFLOW_REF,
            f"{args.command} runs only in {WORKFLOW_PATH} dispatched from main",
            "Dispatch the workflow; run `check` and `observe` locally instead.")


# --------------------------------------------------------------------------
# The release unit


def extract_unit(archive, destination):
    """Extract a flat tar of regular files; refuse links, directories, and unsafe names."""
    safe = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
    try:
        with tarfile.open(archive, "r:") as tar:
            members = tar.getmembers()
            names = [member.name for member in members]
            require(len(names) == len(set(names)), "the unit archive repeats an entry")
            for member in members:
                if not member.isfile() or safe.fullmatch(member.name) is None:
                    refuse("a unit archive entry is not a plain top-level file", detail=repr(member.name))
            for member in members:
                source = tar.extractfile(member)
                assert source is not None
                target = Path(destination) / member.name
                with open(target, "xb") as handle:
                    shutil.copyfileobj(source, handle)
                os.chmod(target, 0o755 if member.mode & 0o100 else 0o644)
    except (OSError, tarfile.TarError) as error:
        refuse(f"cannot read the unit archive ({type(error).__name__})", detail=str(error))


def load_unit(unit_dir, reviewed_sha256, repository):
    """Validate the unit against its reviewed digest and the builder; return (manifest, digest)."""
    require(isinstance(reviewed_sha256, str) and HEX64.fullmatch(reviewed_sha256) is not None,
            "the reviewed manifest digest must be 64 lowercase hex characters")
    require(repository == REPOSITORY, f"this publisher serves only {REPOSITORY}")
    try:
        data = (Path(unit_dir) / MANIFEST_NAME).read_bytes()
    except OSError as error:
        refuse(f"cannot read the release manifest ({type(error).__name__})", detail=str(error))
    digest = sha256_bytes(data)
    require(digest == reviewed_sha256,
            f"release manifest digest {digest} differs from the reviewed digest {reviewed_sha256}")
    try:
        manifest = BUILDER.load_json_bytes(data, "release manifest")
        BUILDER.validate_manifest(manifest)
        BUILDER.verify_outputs(manifest, unit_dir)
    except BUILDER.Refusal as error:
        # The builder's diagnostics quote the manifest and command output: outside text, kept as local detail.
        refuse("the builder refuses the unit",
               "Run `check` on the unit locally to read the builder's reason, then correct the unit.",
               detail=str(error))
    declared_routes(manifest)
    verify_unit_entries(manifest, unit_dir)
    require(manifest["allocation"]["synthetic"] is False, "a synthetic unit is ineligible for publishing")
    for where, value in (("manifest", manifest["repository"]), ("publication", manifest["publication"]["repository"]),
                         ("runtime asset", manifest["runtime"]["asset"]["repository"]),
                         ("catalog", manifest["catalog"]["repository"])):
        require(value == repository, f"{where} repository differs from {repository}")
    return manifest, digest


def declared_routes(manifest):
    """Return the manifest's declared routes in sorted order, independently re-validated against assets and packages."""
    allocation = manifest.get("allocation") if isinstance(manifest, dict) else None
    routes = allocation.get("routes") if isinstance(allocation, dict) else None
    require(isinstance(routes, dict) and frozenset(routes) in DECLARED_ROUTE_SETS,
            "the manifest must declare exactly the catalog route or both account_zip and catalog routes")
    declared = tuple(sorted(routes))
    assets = manifest.get("assets")
    require(isinstance(assets, list) and all(isinstance(asset, dict) for asset in assets),
            "the manifest assets list is malformed")
    roles = [asset.get("role") for asset in assets]
    require(all(isinstance(role, str) for role in roles) and len(roles) == len(set(roles))
            and set(roles) == {"runtime", *declared},
            "the manifest assets do not match its declared routes")
    packages = manifest.get("packages")
    require(isinstance(packages, dict) and set(packages) == set(declared),
            "the manifest packages do not match its declared routes")
    return declared


def verify_unit_entries(manifest, unit_dir):
    """Independently refuse any unexpected or non-regular entry in the unit directory."""
    allowed = {*expected_assets(manifest), BUILDER.catalog_bundle_name(manifest["allocation"]["full_version"]),
               MANIFEST_NAME, f"{MANIFEST_NAME}.sha256"}
    for entry in Path(unit_dir).iterdir():
        require(entry.name in allowed and entry.is_file() and not entry.is_symlink(),
                "the unit contains an unexpected or non-regular entry",
                "Rebuild or re-pack the unit with only the manifest's declared outputs, then run again.")


def expected_assets(manifest):
    return {asset["name"]: asset for asset in manifest["assets"]}


def tag_name(manifest):
    return tag_for(manifest["allocation"]["full_version"])


# --------------------------------------------------------------------------
# Prerequisite receipts


def receipt_inputs(args):
    """Return the bytes of every receipt this run takes, each exactly once.

    `--receipt` names a file. `--receipt-sha256` names a receipt by digest; the publisher finds the file with that
    digest under the `--receipt-dir` directories (the unit artifact and earlier runs' receipt artifacts) and
    ignores every other file there.
    """
    found = []
    for path in args.receipt:
        try:
            found.append(Path(path).read_bytes())
        except OSError as error:
            refuse(f"cannot read a receipt file ({type(error).__name__})", detail=str(error))
    if args.receipt_sha256:
        require(args.receipt_dir, "--receipt-sha256 needs at least one --receipt-dir to read the receipts from")
        pool = {}
        for directory in args.receipt_dir:
            for path in sorted(Path(directory).rglob("*.json")):
                if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_RECEIPT_BYTES:
                    continue
                data = path.read_bytes()
                pool.setdefault(sha256_bytes(data), data)
        for digest in args.receipt_sha256:
            require(HEX64.fullmatch(digest) is not None, "each receipt digest must be 64 lowercase hex characters")
            require(digest in pool, f"no supplied receipt has the digest {digest}",
                    "Name the run whose artifact holds the receipt, or correct the digest.")
            found.append(pool[digest])
    digests = [sha256_bytes(data) for data in found]
    require(len(digests) == len(set(digests)), "a receipt is supplied twice")
    return found


STAGE_AGAIN = "Run stage again and publish with the draft receipt it writes."
# The fields of a receipted asset that publish compares with the release (`unreceipted`), each with the value staging
# verified (`verify_asset`): a draft receipt whose asset holds another value in any of them is refused as it loads, by
# `check` too, since no release could then match it.
RECEIPT_ASSET_FIELDS = {
    "id": lambda value, expected: api_id(value) is not None,
    "name": lambda value, expected: value == expected["name"],
    "size": lambda value, expected: type(value) is int and value == expected["size"],
    "state": lambda value, expected: value == "uploaded",
}


def require_identities(kind, identities, manifest):
    """Refuse a publisher receipt whose identities the operation that takes it cannot use, so that `check` refuses it
    too: each field an operation reads through `receipt_identities`, validated as that operation would. The operation
    still compares them with what it reads."""
    if kind in ("draft", "publication"):
        require(api_id(identities.get("release_id")) is not None, f"the {kind} receipt binds no release_id",
                STAGE_AGAIN if kind == "draft" else None)
    if kind == "draft":
        receipted = identities.get("assets")
        require(isinstance(receipted, list) and receipted and all(isinstance(asset, dict) for asset in receipted),
                "the draft receipt binds no assets", STAGE_AGAIN)
        require(sorted(repr(asset.get("name")) for asset in receipted) == sorted(map(repr, expected_assets(manifest))),
                "the draft receipt does not bind each approved asset once", STAGE_AGAIN)
        require(all(verified(asset.get(field), expected_assets(manifest)[asset["name"]]) for asset in receipted
                    for field, verified in RECEIPT_ASSET_FIELDS.items()),
                "the draft receipt binds an asset with another ID, name, size, or state than staging verified",
                STAGE_AGAIN)
    # A draft receipt records no tag when staging saw none; a publication receipt records the tag it published.
    tag = identities.get("tag") if kind == "draft" else identities if kind == "publication" else None
    if tag is not None:
        require(isinstance(tag, dict) and tag_identity_valid(tag.get("tag_object"), tag.get("tag_object_type")),
                f"the {kind} receipt records no valid tag identity", STAGE_AGAIN if kind == "draft" else None)


def receipt_identities(ctx, kind):
    """The identities of the passing `kind` receipt the run loaded: the one way an operation reads them, so that each
    field it reads is one `require_identities` validated (and `check` refuses what the operation would)."""
    return ctx.receipts[(kind, None)]["identities"]


def load_receipts(blobs, operation, digest, manifest):
    """Load receipts, require the operation's set, and return (by requirement, evidence list)."""
    required = required_receipts(operation, manifest)
    found, evidence = {}, []
    for data in blobs:
        label = f"receipt {sha256_bytes(data)[:12]}"
        require(len(data) <= MAX_RECEIPT_BYTES, f"{label} is larger than {MAX_RECEIPT_BYTES} bytes")
        receipt = strict_json(data, label)
        require(isinstance(receipt, dict) and set(receipt) == set(RECEIPT_KEYS),
                f"{label} must hold exactly {list(RECEIPT_KEYS)}")
        for where, reason in public_findings(receipt):
            # The location names the receipt's own keys: outside text, kept as local detail.
            refuse(f"{label} is not public-safe: {reason}",
                   "A receipt that a workflow reads is public: keep account data, host paths, and other private "
                   "content in a restricted record that the receipt names by digest.", detail=where)
        require(receipt["schema"] == RECEIPT_SCHEMA, f"{label} has another schema")
        require(receipt["status"] in STATUSES, f"{label} has an unknown status")
        for key in ("kind", "procedure_revision", "observed_at", "next_action"):
            require(isinstance(receipt[key], str), f"{label} {key} must be a string")
        for key in ("invocation", "identities", "observations"):
            require(isinstance(receipt[key], dict), f"{label} {key} must be an object")
        for key in ("evidence", "prerequisite_receipts", "limitations"):
            require(isinstance(receipt[key], list), f"{label} {key} must be a list")
        route = receipt["identities"].get("route") if receipt["kind"] == "route" else None
        key = (receipt["kind"], route)
        # Only a kind and route this operation takes are repeated in a message: they are fixed names.
        require(key in required, f"{label} is not a receipt {operation} takes",
                f"Supply only the receipts {operation} takes: "
                + ", ".join(f"{kind}{' for route ' + name if name else ''}" for kind, name in required) + ".")
        require(key not in found, f"more than one {receipt['kind']} receipt{' for ' + str(route) if route else ''}")
        found[key] = receipt
        evidence.append({"kind": receipt["kind"], "route": route, "status": receipt["status"],
                         "sha256": sha256_bytes(data)})
    for kind, route in required:
        what = f"{kind} receipt{' for route ' + route if route else ''}"
        receipt = found.get((kind, route))
        if receipt is None:
            refuse(f"{operation} requires a passing {what}",
                   f"Supply the passing {what} for this manifest; {operation} waits for it.")
        require(receipt["manifest_sha256"] == digest, f"the {what} binds another manifest",
                "Supply receipts observed for this release unit; evidence for another unit does not carry over.")
        require(receipt["status"] == "pass", f"the {what} status is {receipt['status']!r}, not 'pass'",
                f"Resolve the {what} first: a failed or unknown result (an account partial write included) "
                "withholds this operation until a passing receipt replaces it.")
        require_identities(kind, receipt["identities"], manifest)
        # A receipt's digest identifies its bytes, not the evidence in them. Construction and qualification receipts
        # must carry non-empty observations, and a native receipt must name the runtime it qualified. The messages
        # are fixed: the receipt's own values are never repeated.
        if kind in OBSERVED_KINDS:
            require(receipt["observations"], f"the {what} has no observations",
                    f"Supply a {what} that records its observations.")
        if kind == "native":
            named = receipt["observations"].get("runtime_sha256")
            require(isinstance(named, str) and HEX64.fullmatch(named) is not None,
                    f"the {what} lacks a well-formed observations.runtime_sha256",
                    "Supply a native receipt that names the runtime digest it qualified.")
            require(named == manifest["runtime"]["sha256"], f"the {what} qualified another runtime than the manifest's",
                    "Qualify this release unit's runtime; evidence for another runtime does not carry over.")
    return found, evidence


# --------------------------------------------------------------------------
# GitHub


def check_url(url, what):
    parts = urllib.parse.urlsplit(url)
    require(parts.scheme == "https" or (parts.scheme == "http" and loopback(url)),
            f"{what} must use HTTPS (plain HTTP only for a loopback test stub)")
    return parts


class MalformedRedirect(http.client.HTTPException):
    """A response urllib could not follow because it failed to parse its redirect location: a failed read, or an
    unknown write outcome, like any transport failure (`GitHub._call`). It carries no URL text."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    """The REST calls the publisher makes; every write maps an uncertain result to UnknownOutcome."""

    def __init__(self, repository, token, api=DEFAULT_API, uploads=DEFAULT_UPLOADS, downloads=DEFAULT_DOWNLOADS,
                 timeout=120):
        for url, what in ((api, "the API URL"), (uploads, "the uploads URL"), (downloads, "the download base")):
            check_url(url, what)
        self.repository, self.token, self.timeout = repository, token, timeout
        self.api, self.uploads, self.downloads = api.rstrip("/"), uploads.rstrip("/"), downloads.rstrip("/")
        self.opener = urllib.request.build_opener(NoRedirect)
        # Plain HTTP reaches only a loopback test stub (`check_url`): never route it, or its token, through a proxy.
        self.direct = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))

    def label(self, url):
        """Name a request by its path within this repository: public-safe, and the same for any host.

        The path that follows the last repository segment is the one this client built; a base URL's path comes
        before it, and may itself hold the repository.
        """
        path = urllib.parse.urlsplit(url).path
        index = path.rfind(f"/{self.repository}/")
        return path[index + len(self.repository) + 2:] if index >= 0 else "a redirected location"

    def _send(self, method, url, body=None, headers=None, auth=True):
        """Return (status, headers, body); follow GET redirects, dropping authorization off the original host."""
        origin, requested = urllib.parse.urlsplit(url).netloc, url
        for _ in range(6):
            check_url(url, "a request URL")
            request = urllib.request.Request(url, data=body, method=method)
            request.add_header("User-Agent", USER_AGENT)
            request.add_header("X-GitHub-Api-Version", "2022-11-28")
            for name, value in (headers or {}).items():
                request.add_header(name, value)
            parts = urllib.parse.urlsplit(url)
            plain = parts.scheme == "http"
            if auth and self.token and parts.netloc == origin:
                github = (parts.scheme, parts.hostname) in GITHUB_TOKEN_ORIGINS
                request.add_header("Authorization", f"Bearer {self.token if github else PLACEHOLDER_TOKEN}")
            opener = self.direct if plain else self.opener
            try:
                with opener.open(request, timeout=self.timeout) as response:
                    return response.status, response.headers, response.read()
            except ValueError:
                # urllib parses a redirect's location before `NoRedirect` sees it; a malformed one fails here.
                raise MalformedRedirect("a malformed redirect location") from None
            except urllib.error.HTTPError as error:
                with error:
                    payload = error.read()
                if method == "GET" and error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                    try:
                        url = urllib.parse.urljoin(url, error.headers["Location"])
                    except ValueError:
                        raise MalformedRedirect("a malformed redirect location") from None
                    # A disallowed location is a failed read, named by the request this client made (no URL text).
                    if problem_of(lambda: check_url(url, "a redirect location")) is not None:
                        raise ApiError(method, self.label(requested), error.code, reason="a redirect to a disallowed "
                                       "location")
                    continue
                return error.code, error.headers, payload
        # The last location is the provider's text: name the request this client made.
        raise ApiError(method, self.label(requested), body=url.encode(), reason="too many redirects")

    def _call(self, method, url, body=None, headers=None, auth=True, write=False):
        try:
            status, response_headers, payload = self._send(method, url, body, headers, auth)
        except (OSError, http.client.HTTPException, socket.timeout) as error:
            # Only a malformed redirect's text is the client's own (`MalformedRedirect`); other errors may quote a URL.
            reason = str(error) if isinstance(error, MalformedRedirect) else None
            if write:
                raise UnknownOutcome(f"{method} {self.label(url)}: {reason or type(error).__name__}") from None
            raise ApiError(method, self.label(url), 0, str(error).encode(), reason=reason) from None
        if write and (status >= 500 or status in (408, 429)):
            raise UnknownOutcome(f"{method} {self.label(url)} returned HTTP {status}")
        return status, response_headers, payload

    def _write(self, method, url, body, headers, expected):
        check_boundary()  # the last check before the HTTP client sends the request: a signal after it is in flight
        status, _, payload = self._call(method, url, body, headers, write=True)
        if status != expected:
            # Only a 4xx other than 408 or 429 shows the write rejected; any other answer (a 3xx, or a 2xx other than
            # the expected one) may follow a write that applied.
            if 400 <= status < 500 and status not in (408, 429):
                raise ApiError(method, self.label(url), status, payload)
            raise UnknownOutcome(f"{method} {self.label(url)} returned HTTP {status}")
        try:
            result = strict_json(payload, f"the {method} response")
        except Stop:
            result = None
        if not isinstance(result, dict):
            # The write was accepted but its answer cannot be read: treat it as unknown and read it back.
            raise UnknownOutcome(f"{method} {self.label(url)} returned an unreadable HTTP {status} body")
        return result

    def _repo(self, path):
        return f"{self.api}/repos/{self.repository}{path}"

    def _json(self, method, url, status, payload):
        """Decode a read's body; an unreadable body is a failed read (ApiError), never a refusal of the input."""
        try:
            return BUILDER.load_json_bytes(payload, "a response")
        except BUILDER.Refusal:
            raise ApiError(method, self.label(url), status, b"an unreadable response body") from None

    def get_json(self, path, absent_ok=False):
        url = self._repo(path)
        status, _, payload = self._call("GET", url, headers={"Accept": "application/vnd.github+json"})
        if status == 404 and absent_ok:
            return None
        if status != 200:
            raise ApiError("GET", self.label(url), status, payload)
        value = self._json("GET", url, status, payload)
        if value is None:
            # No endpoint read here answers 200 with `null`; absence is a 404, so a null body is a failed read.
            raise ApiError("GET", self.label(url), status, reason="a null body")
        return value

    def paged(self, path):
        """Read a listing page by page until a page holds fewer than 100 items. A page whose IDs are the previous
        page's, or a listing longer than `PAGE_LIMIT` pages, fails the read: the pages do not make one listing."""
        items, page, previous = [], 1, None
        while True:
            batch = self.get_json(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
            if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
                raise ApiError("GET", path.lstrip("/"), 200, b"a body that is not a list of objects")
            ids = [item.get("id") for item in batch]
            if ids == previous:
                raise ApiError("GET", path.lstrip("/"), 200, reason="a page that repeats the previous page")
            items.extend(batch)
            if len(batch) < 100:
                return items
            if page == PAGE_LIMIT:
                raise ApiError("GET", path.lstrip("/"), 200, reason=f"more than {PAGE_LIMIT} pages")
            previous, page = ids, page + 1

    def releases_for_tag(self, tag):
        """Return the releases naming `tag`; each has a numeric ID, the one field of it a receipt may record."""
        releases = [release for release in self.paged("/releases") if release.get("tag_name") == tag]
        if any(api_id(release.get("id")) is None for release in releases):
            raise ApiError("GET", "releases", 200, b"a release without a numeric ID")
        return releases

    def release(self, release_id):
        release = self.get_json(f"/releases/{release_id}", absent_ok=True)
        if release is not None and (not isinstance(release, dict) or api_id(release.get("id")) != release_id):
            raise ApiError("GET", f"releases/{release_id}", 200, reason="another release ID")
        return release

    def release_assets(self, release_id):
        """Return the release's assets; each has a numeric ID and a string name."""
        assets = self.paged(f"/releases/{release_id}/assets")
        if any(api_id(asset.get("id")) is None or not isinstance(asset.get("name"), str) for asset in assets):
            raise ApiError("GET", f"releases/{release_id}/assets", 200, b"an asset without a numeric ID or a name")
        return assets

    def latest_release_id(self):
        latest = self.get_json("/releases/latest", absent_ok=True)
        if latest is None:
            return None
        if not isinstance(latest, dict) or api_id(latest.get("id")) is None:
            raise ApiError("GET", "releases/latest", 200, b"a release without a numeric ID")
        return latest["id"]

    def commit_exists(self, sha):
        return self.get_json(f"/git/commits/{sha}", absent_ok=True) is not None

    def tag(self, tag):
        """Return {tag_object, tag_object_type, commit} for an existing tag ref, or None."""
        ref = self.get_json(f"/git/ref/tags/{urllib.parse.quote(tag, safe='')}", absent_ok=True)
        if ref is None:
            return None
        if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{tag}" or not isinstance(ref.get("object"), dict):
            raise ApiError("GET", f"git/ref/tags/{tag}", 200, b"a wrongly shaped tag ref")
        obj = ref["object"]
        kind, sha = obj.get("type"), obj.get("sha")
        result = {"tag_object": sha, "tag_object_type": kind}
        # Every object ID and type is validated before a request path or a receipt holds it: at each peel, and once
        # more for the object that the last peel returns.
        for _ in range(8):
            require(tag_identity_valid(sha, kind), f"tag {tag} does not peel to a commit")
            if kind != "tag":
                break
            peeled = self.get_json(f"/git/tags/{sha}")
            target = peeled.get("object") if isinstance(peeled, dict) else None
            if not isinstance(target, dict):
                raise ApiError("GET", f"git/tags/{sha}", 200, b"a wrongly shaped tag object")
            kind, sha = target.get("type"), target.get("sha")
        require(kind == "commit" and tag_identity_valid(sha, kind), f"tag {tag} does not peel to a commit")
        result["commit"] = sha
        return result

    def create_release(self, payload):
        return self._write("POST", self._repo("/releases"), json.dumps(payload).encode(),
                           {"Accept": "application/vnd.github+json", "Content-Type": "application/json"}, 201)

    def update_release(self, release_id, payload):
        return self._write("PATCH", self._repo(f"/releases/{release_id}"), json.dumps(payload).encode(),
                           {"Accept": "application/vnd.github+json", "Content-Type": "application/json"}, 200)

    def upload_asset(self, release_id, name, data, content_type):
        url = (f"{self.uploads}/repos/{self.repository}/releases/{release_id}/assets"
               f"?name={urllib.parse.quote(name, safe='')}")
        return self._write("POST", url, data, {"Accept": "application/vnd.github+json", "Content-Type": content_type},
                           201)

    def asset_bytes(self, asset_id):
        url = self._repo(f"/releases/assets/{asset_id}")
        status, _, payload = self._call("GET", url, headers={"Accept": "application/octet-stream"})
        if status != 200:
            raise ApiError("GET", self.label(url), status, payload)
        return payload

    def public_bytes(self, tag, name):
        url = (f"{self.downloads}/{self.repository}/releases/download/"
               f"{urllib.parse.quote(tag, safe='')}/{urllib.parse.quote(name, safe='')}")
        status, _, payload = self._call("GET", url, auth=False)
        return status, payload


def readback(read, settled, judge):
    """The one poll: read until a read settles what the poll waits for (`settled`), or shows a fact that `judge`
    refuses, or the attempts run out; return the last read. `judge`, built by a `judge_*` factory, checks what the
    caller checks in the read it returns, apart from what `settled` waits for, so that no later read replaces one that
    showed a refused fact. A read that shows nothing (None) neither settles a poll nor stops it. Reads only."""
    value = read()
    for _ in range(READBACK_ATTEMPTS - 1):
        if settled(value) or (value is not None and problem_of(lambda: judge(value)) is not None):
            break
        check_boundary()
        time.sleep(READBACK_DELAY)
        value = read()
    return value


def judge_records(manifest, release_id, records=lambda value: [value] if isinstance(value, dict) else [],
                  agree=None, facts=True):
    """A poll's judge of the release's records (`records(value)`): each must still read as this run's release (the
    readback rule, in docs/agents/release-unit.md) and, with `facts`, pass every fact `check_release` judges apart
    from the state the poll waits for, and show a known state, since one in no known state settles no poll; given
    `agree` (the expected `asset_keys`), each record of this release must carry that asset list (the asset agreement
    rule). No read may list the release more than once. A read that shows no record judges nothing: absence
    neither settles a poll after publication nor stops it, and the final pass refuses it if the last read shows it."""
    def judge(value):
        for record in records(value):
            require(still_ours(record, manifest, release_id), str(moved_reason(record, manifest, release_id)))
            if facts:
                check_release(record, manifest, None, release_id)
                # A `draft` that is not JSON true or false would neither settle the poll nor stop it, and a later read
                # would replace it: the poll stops at it, and the final pass judges it.
                state = release_state(record)
                require(state != "in no known state", f"release {release_id} is {state}")
            require(agree is None or asset_keys(record.get("assets")) == agree, "another asset list")
        # Every record is this release, so a second one lists it twice, which the pass refuses (`snapshot_problems`).
        require(len(records(value)) <= 1, f"the releases naming {tag_name(manifest)} list release {release_id} more "
                "than once")
    return judge


def judge_tag(manifest):
    """A poll's judge of the tag, which it waits for to exist: it must peel to the candidate."""
    return lambda current: require_tag_at_candidate(manifest, current)


def judge_one_release(manifest):
    """A poll's judge of the releases listing after a draft creation whose answer was lost: at most one names the
    tag, and the one it names passes the draft checks, since stage takes that record as its draft."""
    tag = tag_name(manifest)

    def judge(listed):
        ids = [item.get("id") for item in listed]
        if len(ids) > 1:
            raise Stop("fail", f"the releases naming {tag} are {ids}: a competing writer created another",
                       "Reconcile the competing releases (Publisher, Recover, in docs/agents/release-unit.md); stage "
                       "refuses until exactly one draft names the tag.")
        for record in listed:  # the listing validated the ID
            check_release(record, manifest, True, record.get("id"))
    return judge


def judge_asset_lists(*expected):
    """A poll's judge of the asset listing's `asset_keys` while it waits for one of the `expected` lists: a read that
    shows another list disagrees with each of them (the asset agreement rule)."""
    return lambda shown: require(shown in expected, "the asset listing shows neither GitHub's answer's asset list nor "
                                 "the draft receipt's")


def judge_uploads(manifest, uncertain):
    """The upload gate, and a poll's judge of the asset listing: it refuses what `verify_release_assets` refuses from
    the list alone, an asset under a name the manifest does not approve or an approved name listed more than once,
    so that no later read replaces one that showed either. An asset whose upload had an unknown outcome (`uncertain`,
    by name) listed twice is named as such, since which of its listings that upload wrote is unknown."""
    expected = expected_assets(manifest)

    def judge(listed):
        names = [asset.get("name") for asset in listed]
        for asset in listed:  # an unapproved name is the provider's text: the message names the asset by its ID
            require(asset.get("name") in expected, f"the release holds an unapproved asset (ID {asset.get('id')})",
                    RECONCILE_UNAPPROVED)
        twice = sorted(name for name in set(names) if names.count(name) > 1)
        if twice:
            refuse(f"the release lists {twice[0]!r}" + (", whose upload had an unknown outcome," if twice[0] in
                   uncertain else "") + " more than once", RECONCILE_ASSET)
    return judge


def asset_keys(assets):
    """The sorted ID and name of each asset a list (an answer, a listing, or a receipt) shows, or None for no list or a
    malformed one (an item that is not an object with a valid ID and a name)."""
    if not isinstance(assets, list) or not all(isinstance(asset, dict) and api_id(asset.get("id")) is not None and
                                               isinstance(asset.get("name"), str) for asset in assets):
        return None
    return sorted(repr((asset.get("id"), asset.get("name"))) for asset in assets)


def answer_record(answer, release_id):
    """GitHub's answer to an update sent to release `release_id`'s own URL, as that release's record, and whether it
    acknowledges the write. The ID decides only that: an answer that names no valid release ID does not show the
    write applied, but it answers for no other release, so every other fact of it, its asset list included, is judged
    as a read of this release is."""
    acknowledged = api_id(answer.get("id")) is not None
    return (answer if acknowledged else {**answer, "id": release_id}), acknowledged


def resolve(read, settled, judge, message, next_action, stop: typing.Callable[..., Stop] = Stop) -> typing.Any:
    """Read back an unknown write; a failed read leaves the outcome unknown, never fail or refused. A read that `judge`
    refuses fails the run here, before the caller tests what `settled` waits for: the poll stops at that read whether or
    not it settles, and a confirmed fact outranks an unsettled one."""
    try:
        value = readback(read, settled, judge)
    except (ApiError, Stop) as error:
        raise stop("unknown", f"{message}, and reading it back failed: {error}", next_action,
                   getattr(error, "detail", None)) from None
    refused = None if value is None else problem_of(lambda: judge(value))
    if isinstance(refused, Stop):
        raise stop("fail", f"{message}, and {refused}", refused.next_action, refused.detail)
    return value


# --------------------------------------------------------------------------
# Observations


def check_tag(gh, manifest, observations):
    """Observe the version's tag; refuse one that peels anywhere but the candidate."""
    observed = gh.tag(tag_name(manifest))
    observations["tag"] = observed
    require_tag_at_candidate(manifest, observed)
    return observed


def require_tag_at_candidate(manifest, observed):
    """Refuse a tag that peels anywhere but the candidate, or that is not the tag object the manifest binds."""
    tag, candidate = tag_name(manifest), manifest["candidate_commit"]
    publication = manifest["publication"]
    if observed is not None:
        require(observed["commit"] == candidate,
                f"tag {tag} peels to {observed['commit']}, not the candidate {candidate}: the source is stale",
                "Reconcile the existing tag with the release inventory; the publisher never moves a tag.")
    if publication["tag_object"] is not None:
        require(observed is not None and (observed["tag_object"], observed["tag_object_type"])
                == (publication["tag_object"], publication["tag_object_type"]),
                f"the manifest binds tag object {publication['tag_object']} ({publication['tag_object_type']}), "
                f"but the observed tag is {observed}")


def describe_tag(observed):
    """A tag's object and type as validated identities, or None for no tag."""
    return f"{observed['tag_object']} ({observed['tag_object_type']})" if observed else None


def require_recorded_tag(tag, observed, recorded, source):
    """Refuse a tag whose object or type differs from what an earlier step's receipt recorded.

    `recorded` is None when that step saw no tag; publication then creates it, and its receipt records it.
    """
    if recorded is None:
        return
    want = (recorded.get("tag_object"), recorded.get("tag_object_type")) if isinstance(recorded, dict) else None
    if want is None or not tag_identity_valid(*want):
        refuse(f"the {source} receipt records no valid tag identity")
    got = (observed["tag_object"], observed["tag_object_type"]) if observed else None
    if got != want:
        refuse(f"tag {tag} reads as {describe_tag(observed)}, not the tag object {want[0]} "
               f"({want[1]}) that the {source} receipt records: the tag was replaced",
               "Reconcile the tag with the receipts; the publisher never moves or replaces a tag.")


def check_release(release, manifest, draft, release_id):
    """Judge one record of the release the caller identified by `release_id`, a validated ID: a draft (`draft`
    true), published (false), or in a state the caller does not judge (None). A record may come from an answer
    nothing has validated, so messages name only `release_id` and fixed or manifest values."""
    tag = tag_name(manifest)
    candidate = manifest["candidate_commit"]
    require(release.get("id") == release_id, f"release {release_id}'s record names another release ID")
    require(release.get("tag_name") == tag, f"release {release_id} names another tag")
    require(release.get("prerelease") is False, f"release {release_id} is a prerelease")
    state = release_state(release)  # a `draft` that is not JSON true or false is in no known state
    if draft:
        require(state == "a draft",
                f"release {release_id} for {tag} is {'already published' if state == 'published' else state}",
                "Staging changes only a draft; use publish/promote, or reconcile the published release."
                if state == "published" else None)
        require(release.get("target_commitish") == candidate,
                f"draft {release_id} targets another commit than the candidate {candidate}",
                "Reconcile the draft: it was staged for another source.")
    elif draft is False:
        require(state == "published",
                f"release {release_id} for {tag} is {'still a draft' if state == 'a draft' else state}",
                CONFIRM_PUBLICATION if state == "in no known state" else None)


def describe_asset(asset):
    return {key: asset.get(key) for key in ("id", "name", "size", "state", "digest")}


def verify_asset(gh, asset, expected):
    """Return None when a provider asset holds exactly the expected bytes, else the reason it differs."""
    # A reason names only the expected values: the provider's own fields are outside text.
    if asset.get("state") != "uploaded":
        return "its state is not 'uploaded' (an incomplete upload)"
    if not RECEIPT_ASSET_FIELDS["size"](asset.get("size"), expected):  # an integer: 36049.0 == 36049 in Python
        return f"its size differs from {expected['size']}"
    digest = asset.get("digest")
    if digest is not None and digest != f"sha256:{expected['sha256']}":
        return f"its provider digest differs from sha256:{expected['sha256']}"
    data = gh.asset_bytes(asset["id"])
    if len(data) != expected["size"] or sha256_bytes(data) != expected["sha256"]:
        return f"retrieved bytes hash to {sha256_bytes(data)}, not {expected['sha256']}"
    return None


RECONCILE_ASSET = ("Preserve the exposed asset and reconcile it: an upload retry never replaces different bytes, "
                   "and changed content needs a new identity. An incomplete (starter) upload holds no bytes; "
                   "after reading it back, remove it by hand before staging again.")
RECONCILE_UNAPPROVED = "Reconcile the unapproved asset; the publisher never deletes or replaces one."
RECONCILE_PUBLISHED = ("Reconcile the published release's assets by hand: stage changes only a draft, and the "
                       "publisher never adds or replaces an asset of a published release; promotion is withheld.")
CONFIRM_PUBLICATION = ("Read the release back before any further write; publish again only once it is confirmed to be "
                       "an unchanged draft.")
# A release is made a draft by hand only while it still reads as this run's release, the identity the automatic revert
# also checks: any other record may now serve another release, and its visibility is not this procedure's to change.
THIS_RELEASE = "the release ID this run recorded, the manifest's tag, and the candidate as its target"
ESCALATE = "do not change its visibility, and escalate for a recorded maintainer decision"
NOT_THIS_RELEASE = f"If it does not, it may now serve another release: {ESCALATE}."
MAKE_DRAFT_BY_HAND = (f"Read the release back with `observe`. If it still shows {THIS_RELEASE}, make it a draft again "
                      "by hand, outside the publisher, then reconcile its assets with the draft receipt. "
                      f"{NOT_THIS_RELEASE} Promotion is withheld.")
CONFIRM_BEFORE_REVERT = ("Read the release back with `observe` and compare its assets with the draft receipt. If they "
                         "match and it reads as published at both its own endpoint and the releases listing, dispatch "
                         "publish again: it verifies the publication without a write. If they match and it reads as a "
                         "draft, it was returned to draft: publish again on the same receipts only if the draft "
                         "receipt recorded the tag, and otherwise stage again and requalify (Publisher, Recover, in "
                         f"docs/agents/release-unit.md). If they differ and the release still shows {THIS_RELEASE}, "
                         "make it a draft by hand, outside the publisher, then reconcile its assets with the draft "
                         f"receipt; if they differ and it does not, {ESCALATE}. Promotion is withheld.")
INTERRUPTED_BEFORE_REVERT = ("The release may be serving an unapproved change: the run was interrupted before it "
                             "returned the release to draft. Read it back now with `observe`. If it still shows "
                             f"{THIS_RELEASE}, make it a draft by hand, outside the publisher, then reconcile its "
                             f"assets with the manifest. {NOT_THIS_RELEASE} Promotion is withheld.")
MAY_BE_PUBLIC = ("The release may be public with changed assets. Read it back now with `observe`. If it is published "
                 f"and still shows {THIS_RELEASE}, make it a draft by hand, outside the publisher, then reconcile its "
                 f"assets with the draft receipt; if it is published and does not, {ESCALATE}; if it is a draft, "
                 "reconcile its assets before publishing again. Promotion is withheld.")


def also_failed(errors):
    """The note that names failed reads beside the contradiction a check reports, or "" when none failed."""
    return f" (a read also failed: {'; '.join(map(str, errors))})" if errors else ""


def verify_release_assets(gh, release_id, manifest):
    """Return ({name: listed asset}, missing names, failed reads); refuse anything unapproved, incomplete, or
    different.

    Nothing the read finds stops the rest of it: every listed asset is judged, and the bytes of every listing of an
    approved name are read, so that no refusal hides another asset that is unapproved, listed twice, or different, and
    the listing's order changes nothing but which one the message names. A refusal names the first unapproved asset,
    else the first listed twice, else the first that differs, and carries, as its `change`, every such asset and every
    missing name, with every listing of an approved name (`asset_change`), and names every read that failed. Without a
    refusal, a failed read is returned, not raised: the caller judges the missing names first, and an asset whose read
    failed is not verified.
    """
    expected, listed = expected_assets(manifest), gh.release_assets(release_id)
    names = [asset["name"] for asset in listed]
    change = {(None, name, "missing") for name in set(expected) - set(names)}
    present, approved, failed, refusals = {}, [], [], []
    for asset in listed:
        name, detail = asset["name"], repr(describe_asset(asset))
        if name not in expected:
            # An unapproved name is the provider's text: the message names the asset by its ID.
            change.add((asset["id"], name, "unapproved"))
            refusals.append((0, f"the release holds an unapproved asset (ID {asset['id']})", RECONCILE_UNAPPROVED,
                             detail))
            continue
        if names.count(name) > 1:
            change.add((asset["id"], name, "duplicate"))
            refusals.append((1, f"the release holds asset {name!r} twice"))
        present.setdefault(name, asset)
        approved.append(asset)
        try:
            reason = verify_asset(gh, asset, expected[name])
        except ApiError as error:
            failed.append(error)
            continue
        if reason is not None:
            change.add((asset["id"], name, "differs"))
            refusals.append((2, f"asset {name!r} (ID {asset['id']}) differs from the manifest: {reason}",
                             RECONCILE_ASSET, detail))
    try:
        if refusals:  # the first refusal by kind, with every read that failed, wherever it came in the listing
            _, message, *rest = min(refusals, key=lambda refusal: refusal[0])
            refuse(message + also_failed(failed), *rest)
    except Stop as stop:
        stop.change = frozenset(change), approved
        raise
    return present, sorted(set(expected) - set(present)), failed


STATE_DISAGREES = ("The release's own endpoint and the releases listing disagree on its state, as when one of them "
                   "lags: read the release back with `observe`, and dispatch {operation} again once it shows the same "
                   "state at both.")


def state_disagrees(operation):
    """The next action when the two release reads disagree: the operation that met it runs again."""
    return STATE_DISAGREES.format(operation=operation)

PUBLISHED_DURING_STAGING = ("The release was published during staging and may hold an asset this run uploaded. Read it "
                            f"back with `observe`. If it still shows {THIS_RELEASE}, make it a draft by hand, outside "
                            f"the publisher, then reconcile its assets with the manifest. {NOT_THIS_RELEASE} "
                            "Promotion is withheld.")
READ_BY_ID = ("Read it back by the release ID this run recorded, with a read-only authenticated lookup such as `gh api "
              "repos/<owner>/<repo>/releases/<release-id>` (`observe` lists only the releases that name the manifest's "
              "tag)")
MOVED = (f"no longer shows {THIS_RELEASE}: it may now serve another release. {READ_BY_ID}; {ESCALATE}. Promotion is "
         "withheld.")
STAGED_RELEASE_MOVED = f"The release this run staged is published and {MOVED}"
# `observe` lists by tag, so a created draft that another writer retagged never shows there: the wait needs a way out.
CREATED_NOT_VISIBLE = ("A retagged draft never shows there: read it by its ID (`gh api "
                       "repos/<owner>/<repo>/releases/<release-id>`) with a credential that has push access to the "
                       f"repository; if it no longer names the tag, {ESCALATE}. Stage again only once that read "
                       "returns 404 and a second read returns 404 again.")
REVERT_ANSWER_MOVED = f"In GitHub's answer to the revert, the release {MOVED}"
REVERT_READBACK_MOVED = f"After the revert, the release {MOVED}"
PUBLISH_ANSWER_MOVED = f"In GitHub's answer to the publication, the release {MOVED}"
PUBLISH_READBACK_MOVED = f"After publication, the release {MOVED}"
PUBLISH_FIRST_PASS_MOVED = f"On the run's first read, the release {MOVED}"
REVERT_CHECK_MOVED = f"Just before the revert, the release {MOVED}"
UNREAD_ESCALATION = (f"The release was not read back as {THIS_RELEASE}. {READ_BY_ID}; {ESCALATE}. Promotion is "
                     "withheld.")
RECONCILE_RELEASES = ("Reconcile the releases for this tag before continuing (Publisher, Recover, in "
                      "docs/agents/release-unit.md).")
ASSETS_DISAGREE_READ = ("Read the release back with `observe` and compare the asset list each read shows with the "
                        "receipts; run the step again once every read agrees.")
ASSETS_DISAGREE = f"{ASSETS_DISAGREE_READ} Promotion is withheld."
DOWNLOAD_WITHHELD = ("Promotion is withheld until ordinary public download works; record a failed public-download "
                     "receipt and repair the release.")
UNREAD = object()  # a fact that a pass does not read


def release_state(release):
    """How one read shows the release: absent, a draft, or published."""
    if release is None:
        return "absent"
    draft = release.get("draft")  # only JSON true or false: 1 == True in Python
    return "a draft" if draft is True else "published" if draft is False else "in no known state"


def wrote_upload(record):
    """Whether this run may have uploaded an asset."""
    return any(entry.get("action") == "upload" and entry.get("outcome") in Record.WROTE
               for entry in record.observations["effects"])


def release_reads(snapshot, release_id):
    """The records of the release that a pass read: its own endpoint and its entry in the listing."""
    reads = [] if isinstance(snapshot.endpoint, Failed) else [snapshot.endpoint]
    if not isinstance(snapshot.listing, Failed):
        reads += [release for release in snapshot.listing if release.get("id") == release_id]
    return reads


def staging_action(reads, manifest, release_id, default):
    """The next action when staging meets its release published after an upload of this run: make it a draft by hand
    only while every published record still reads as this run's release (as the automatic revert requires)."""
    published = [read for read in reads if release_state(read) == "published"]
    if not published:
        return default
    if all(still_ours(read, manifest, release_id) for read in published):
        return PUBLISHED_DURING_STAGING
    return STAGED_RELEASE_MOVED


def failed_reads(problems, order=None):
    """The note that names a pass's failed reads beside the contradiction it reports, or "" when none failed."""
    return also_failed([problems[fact] for fact in dict.fromkeys(order or problems)
                        if problems.get(fact) is not None and not isinstance(problems[fact], Stop)])


def confirmed_contradiction(problems, order):
    """Take a pass's problems in `order` and return (fact, contradiction, note) for the first fact a read confirmed
    to contradict what the pass expects, so that a failed read of another fact cannot hide it; `note` names the
    failed reads beside it. Return None when no read confirmed a contradiction."""
    for fact in dict.fromkeys(order):
        if isinstance(problems.get(fact), Stop):
            return fact, problems[fact], failed_reads(problems, order)
    return None


def first_contradiction(problems, order):
    """As `confirmed_contradiction`; with no contradiction, raise the first failed read (unknown after a write,
    refused before one); with no problem, return None."""
    found = confirmed_contradiction(problems, order)
    if found is None:
        for fact in dict.fromkeys(order):
            if problems.get(fact) is not None:
                raise problems[fact]
    return found


def require_same_state(release_id, endpoint, listed, operation):
    """Refuse when the release's own endpoint and the releases listing disagree on its state: neither read alone
    decides whether a release is published."""
    if release_state(endpoint) != release_state(listed):
        refuse(f"release {release_id} is {release_state(endpoint)} at its own endpoint but {release_state(listed)} in "
               "the releases listing", state_disagrees(operation))


class Failed(typing.NamedTuple):
    """A read that returned no value: an `ApiError` (no usable answer) or a `Stop` (an answer the read refuses)."""

    error: Exception


class Snapshot(typing.NamedTuple):
    """One pass over a release's recorded state; each fact is its value, `Failed`, or `UNREAD`."""

    assets: typing.Any  # (listed assets by name, missing names, failed reads of their bytes)
    downloads: typing.Any  # {name: (HTTP status, SHA-256 of the body)}
    endpoint: typing.Any  # the release at its own endpoint, or None when it reads as absent
    listing: typing.Any  # the releases naming the tag
    tag: typing.Any  # the tag as `GitHub.tag` reads it, or None


def problem_of(check):
    """Run `check`; return the `ApiError` or `Stop` it raised, or None."""
    try:
        check()
    except (ApiError, Stop) as problem:
        return problem
    return None


def attempt(read):
    """Run one read of a pass; keep a failure as `Failed`, so that the pass goes on and its caller judges it whole."""
    try:
        return read()
    except (ApiError, Stop) as error:
        return Failed(error)


def anonymous_downloads(gh, manifest):
    """Download each approved asset without authentication: {name: (HTTP status, SHA-256 of the body)}, or, for a
    download whose read failed, {name: its `ApiError`}.

    No answer, or HTTP 408, 429, or 5xx, is a failed read, not a failed download; it does not stop the other
    downloads, so that it hides none that fails or differs.
    """
    tag, downloads = tag_name(manifest), {}
    for name in sorted(expected_assets(manifest)):
        try:
            status, data = gh.public_bytes(tag, name)
            if status >= 500 or status in (408, 429):
                raise ApiError("GET", "a release asset download", status)
        except ApiError as error:
            downloads[name] = error
            continue
        downloads[name] = (status, sha256_bytes(data))
    return downloads


def release_snapshot(gh, manifest, release_id, records_only=False, downloads=False, settle=False, contain=None,
                     agree=None):
    """Read the release's whole recorded state in one pass; decide nothing.

    The reads run in one fixed order: the assets (verified by their bytes) and, with `downloads`, each asset's
    anonymous download, which are the slow reads; then the release at its own endpoint and the releases listing for
    its tag, so that a state change during the slow reads is seen; and the tag last, since nothing contains a tag
    changed after its read. `records_only` reads the two release records alone. After the publication write
    (`settle`), a read that can lag the write is read back until it shows it: the endpoint until it shows the release
    published, the listing until it shows the endpoint's state, and the tag until it exists. `contain`, when given, is
    called with the pass so far (the assets and the endpoint) before the listing and tag reads, which can wait.
    The release polls stop at the first record that `judge_records` refuses: one that no longer reads as this run's
    release, fails another fact `check_release` judges, shows no known state, or, given `agree` (the expected
    `asset_keys`), carries another asset list. A read that shows no record (the release absent at its endpoint or
    missing from the listing) neither settles a poll nor stops it: it is the lag the poll waits out, and the final
    pass refuses it if the last read still shows it.
    """
    tag = tag_name(manifest)
    assets = public = current = UNREAD
    if not records_only:
        assets = attempt(lambda: verify_release_assets(gh, release_id, manifest))
        if downloads:
            public = attempt(lambda: anonymous_downloads(gh, manifest))
    if settle:
        endpoint = attempt(lambda: readback(lambda: gh.release(release_id),
                                            lambda value: value is not None and value.get("draft") is False,
                                            judge_records(manifest, release_id, agree=agree)))
    else:
        endpoint = attempt(lambda: gh.release(release_id))
    if contain is not None:
        contain(Snapshot(assets, public, endpoint, UNREAD, UNREAD))
    if settle and not isinstance(endpoint, Failed):
        listing = attempt(lambda: readback(lambda: gh.releases_for_tag(tag), lambda listed: any(
            release.get("id") == release_id and release_state(release) == release_state(endpoint)
            for release in listed), judge_records(manifest, release_id, lambda listed: listed, agree)))
    else:
        listing = attempt(lambda: gh.releases_for_tag(tag))
    if not records_only:
        current = attempt(lambda: readback(lambda: gh.tag(tag), lambda value: value is not None, judge_tag(manifest))
                          if settle else gh.tag(tag))
    return Snapshot(assets, public, endpoint, listing, current)


def snapshot_problems(snapshot, manifest, release_id, operation, draft, receipted=None, tag=None, agree=False):
    """Judge a pass against the expected release; return {fact: problem} for each fact that fails.

    A problem is the `ApiError` of a failed read or a `Stop` that names the contradiction. Exactly the receipted
    release names the tag, in the same state in the listing as at its own endpoint, and both records pass
    `check_release` for `draft` (None judges their identity alone). The assets are every approved asset with the
    manifest's bytes and, given `receipted`, exactly those, by ID, name, size, and state (`unreceipted`). Each
    download, when read, succeeds with the manifest's digest. The tag meets `tag`, a function that
    returns its problem or None, when given, peels to the candidate, and is the tag object the manifest binds. The
    facts are judged in the order listing, endpoint, assets, downloads, tag, and a pass before a write raises the first
    contradiction (naming any failed read beside it) or else the first failed read. A disagreement between the two
    records names `operation` as the step to run again. With `agree`, each record of the release must also carry
    the asset list of `receipted`, or else of the pass's own asset read (the asset agreement rule).
    """
    def read(value):
        if isinstance(value, Failed):
            raise value.error
        return value

    def listing():
        listed = read(snapshot.listing)
        ids = [release.get("id") for release in listed]
        require(ids == [release_id], f"the releases naming {tag_name(manifest)} are {ids}, not exactly the receipted "
                f"{release_id}", RECONCILE_RELEASES)
        if not isinstance(snapshot.endpoint, Failed):
            require_same_state(release_id, snapshot.endpoint, listed[0], operation)
        # With the endpoint unread, the listing alone does not show that a published release is still a draft: it may
        # lag the write. Its identity is judged all the same.
        check_release(listed[0], manifest, draft if draft or not isinstance(snapshot.endpoint, Failed) else None,
                      release_id)

    def endpoint():
        release = read(snapshot.endpoint)
        require(release is not None, f"release {release_id} reads as absent at its own endpoint")
        check_release(release, manifest, draft, release_id)

    def assets():
        try:
            present, missing, failed = read(snapshot.assets)
            require(not missing, f"release {release_id} lacks {missing}{also_failed(failed)}",
                    "Stage the missing assets first.")
            require(not unreceipted(present.values(), receipted),
                    f"release {release_id} no longer holds the receipted assets{also_failed(failed)}",
                    "Stage again and requalify the draft.")
            if failed:
                raise failed[0]
        except Stop as stop:
            if draft:
                raise
            # A published release's assets are reconciled by hand: staging changes only a draft.
            raise Stop(stop.status, str(stop), RECONCILE_PUBLISHED, stop.detail) from None

    def downloads():
        expected, results = expected_assets(manifest), sorted(read(snapshot.downloads).items())
        failed = [result for _, result in results if isinstance(result, ApiError)]
        for name, result in results:
            if not isinstance(result, ApiError):
                status, digest = result
                require(status == 200 and digest == expected[name]["sha256"],
                        f"anonymous download of {name} failed or differs (status {status}){also_failed(failed)}",
                        DOWNLOAD_WITHHELD)
        if failed:
            raise failed[0]

    def tag_fact():
        current = read(snapshot.tag)
        expected = tag(current) if tag is not None else None
        if expected is not None:
            raise expected
        require_tag_at_candidate(manifest, current)

    def agreement():
        if receipted is None and not (isinstance(snapshot.assets, tuple) and isinstance(snapshot.assets[0], dict)):
            return  # nothing to compare with: the asset read failed, and that fact reports it
        expected = asset_keys(receipted if receipted is not None else
                              [describe_asset(asset) for asset in snapshot.assets[0].values()])
        listed = snapshot.listing if isinstance(snapshot.listing, list) else []
        for where, release in (("at its own endpoint", snapshot.endpoint), *(("in the releases listing", record)
                                                                             for record in listed)):
            if isinstance(release, dict) and release.get("id") == release_id:
                require(asset_keys(release.get("assets")) == expected, f"release {release_id}'s record {where} "
                        "shows another asset list than the run's other reads, or none", ASSETS_DISAGREE)

    facts = {"listing": listing, "endpoint": endpoint, "assets": assets, "downloads": downloads, "tag": tag_fact}
    if agree:
        facts["agreement"] = agreement
    problems = {fact: problem_of(check) for fact, check in facts.items() if getattr(snapshot, fact, None) is not UNREAD}
    return {fact: problem for fact, problem in problems.items() if problem is not None}


def require_snapshot(problems):
    """Before a write: raise the pass's first contradiction, naming any failed read beside it, or else its first failed
    read."""
    found = first_contradiction(problems, tuple(problems))
    if found is not None:
        _, problem, note = found
        raise Stop(problem.status, f"{problem}{note}", problem.next_action, problem.detail)


def tag_unchanged(tag, first, operation, next_action):
    """Expect the tag exactly as the run's first read showed it: one that appeared, moved, or changed during the
    operation's checks is not the tag they allowed."""
    def problem(current):
        if current == first:
            return None
        return Stop("refused", f"tag {tag} changed during {operation}'s checks: it reads as {describe_tag(current)}, "
                    f"not {describe_tag(first)}", next_action)
    return problem


def tag_recorded(tag, recorded, source):
    """Expect the tag object that the `source` receipt records; with none recorded, the write created the tag, which
    is a lightweight tag: an annotated tag is another writer's, and is not adopted."""
    def problem(current):
        if recorded is None:
            if current is None:
                return Stop("refused", f"tag {tag} is absent after the write that creates it",
                            "Reconcile the tag; promotion is withheld.")
            if current["tag_object_type"] == "tag":
                return Stop("refused", f"tag {tag} reads as {describe_tag(current)}, an annotated tag that the "
                            f"{source} receipt does not record and that publication does not create",
                            "Reconcile the tag; promotion is withheld.")
            return None
        return problem_of(lambda: require_recorded_tag(tag, current, recorded, source))
    return problem


# --------------------------------------------------------------------------
# Receipts


class Record:
    """Collects the receipt for one operation."""

    WROTE = ("sent", "applied", "unknown", "visible")

    def __init__(self, operation, kind, args):
        self.operation, self.kind = operation, kind
        digest = getattr(args, "manifest_sha256", None)
        self.digest = digest if isinstance(digest, str) and HEX64.fullmatch(digest) else None
        self.revision: str | None = None
        self.observations: dict[str, typing.Any] = {"effects": []}
        self.identities = {}
        self.evidence = []
        self.prerequisites = []
        self.limitations = []
        self.boundary = Boundary()  # main installs it as the run's signal handler
        # (release ID, why, detail) once a containment revert is due (confirmed, and its record read as this run's
        # release just before it): an interrupted run that then records no revert sent records it withheld (`finish`).
        self.revert_due: tuple | None = None
        self.invocation = {
            "operation": operation,
            "repository": REPOSITORY if getattr(args, "repository", None) == REPOSITORY else UNRECOGNIZED,
            "workflow": workflow_invocation(),
        }

    def effect(self, action, **details):
        entry = {"action": action, **details}
        self.observations["effects"].append(entry)
        return entry

    def write(self, action, **details):
        """Record a write before sending it, so an interrupted run still names it; after a signal, send none."""
        self.boundary.check()
        return self.effect(action, outcome="sent", **details)

    @property
    def wrote(self):
        return any(entry.get("outcome") in self.WROTE for entry in self.observations["effects"])

    def receipt(self, status, next_action) -> dict[str, typing.Any]:
        return redact({
            "schema": RECEIPT_SCHEMA,
            "kind": self.kind,
            "status": status,
            "manifest_sha256": self.digest,
            "procedure_revision": self.revision or "unknown",
            "invocation": self.invocation,
            "observed_at": now(),
            "evidence": self.evidence,
            "prerequisite_receipts": self.prerequisites,
            "identities": self.identities,
            "observations": self.observations,
            "limitations": self.limitations,
            "next_action": next_action,
        })


class Context(typing.NamedTuple):
    unit: Path
    manifest: dict
    digest: str
    receipts: dict
    evidence: list
    revision: str
    workflows: dict


def unit_directory(args, scratch):
    if args.unit_archive is not None:
        directory = Path(scratch) / "unit"
        directory.mkdir()
        extract_unit(args.unit_archive, directory)
        return directory
    # Resolve once: later Git commands run with `-C` in a scratch repository, where a relative path would not resolve.
    return Path(args.unit).resolve()


def prepare(args, operation, scratch):
    """The validation every operation and `check` share, before any request or write."""
    revision = publisher_identity()
    unit = unit_directory(args, scratch)
    manifest, digest = load_unit(unit, args.manifest_sha256, args.repository)
    workflows = check_workflows(manifest["candidate_commit"], revision, operation)
    receipts, evidence = load_receipts(receipt_inputs(args), operation, digest, manifest)
    return Context(unit, manifest, digest, receipts, evidence, revision, workflows)


def github_for(args):
    token = os.environ.get("GITHUB_TOKEN", "")
    require(token, "GITHUB_TOKEN must hold a token that can read draft releases")
    return GitHub(args.repository, token, args.api_url, args.uploads_url, args.download_base)


def common_identities(ctx, args):
    manifest = ctx.manifest
    return {"repository": args.repository, "tag_ref": f"refs/tags/{tag_name(manifest)}",
            "source_commit": manifest["candidate_commit"], "full_version": manifest["allocation"]["full_version"]}


# --------------------------------------------------------------------------
# stage


def stage(ctx, record, gh, args):
    manifest, digest, unit = ctx.manifest, ctx.digest, ctx.unit
    tag, candidate = tag_name(manifest), manifest["candidate_commit"]
    record.limitations += [
        "A draft receipt covers the draft's provider state and authenticated retrieval only; native, route, "
        "and public-download evidence remain separate.",
        "The release listing is read through the provider API, which may lag a concurrent write; the final "
        "readback repeats it.",
    ]

    require(gh.commit_exists(candidate), f"the candidate {candidate} is not in {args.repository}",
            "Push the reviewed candidate to the repository before staging.")
    check_tag(gh, manifest, record.observations)
    releases = gh.releases_for_tag(tag)
    record.observations["releases_before"] = [release.get("id") for release in releases]
    require(len(releases) <= 1, f"{len(releases)} releases name {tag}: competing writers or an unreconciled inventory",
            "Reconcile the releases that name this tag before staging.")
    expected_id = manifest["publication"]["release_id"]
    if releases:
        release = releases[0]
        require(expected_id is None or release.get("id") == expected_id,
                f"draft {release.get('id')} is not the manifest's release {expected_id}")
        check_release(release, manifest, True, release["id"])  # the listing validated the ID
        record.observations["draft"] = "reconciled"
    else:
        require(expected_id is None, f"the manifest binds release {expected_id}, which no longer exists",
                "Reconcile the missing release; the publisher does not recreate a bound release.")
        payload = {"tag_name": tag, "target_commitish": candidate, "name": tag, "draft": True, "prerelease": False,
                   "body": (f"computer-use-linux {manifest['allocation']['full_version']} (KDE Wayland x86_64).\n\n"
                            f"Release-unit manifest SHA-256: `{digest}`\nSource commit: `{candidate}`\n")}
        entry = record.write("create-draft")
        try:
            created = gh.create_release(payload)
            if api_id(created.get("id")) is None:
                # The write was accepted, but its answer names no release: as unresolved as an unreadable answer.
                raise UnknownOutcome("POST releases returned no valid release ID")
            entry.update(outcome="applied", release_id=api_id(created.get("id")))
            try:  # the answer is the release as GitHub stored it, which no later read can show
                check_release(created, manifest, True, api_id(created.get("id")))
            except Stop as stop:
                raise Stop("fail", f"GitHub's answer to draft creation shows that {stop}", stop.next_action) from None
        except UnknownOutcome as error:
            entry.update(outcome="unknown", error=str(error))
            found = resolve(lambda: gh.releases_for_tag(tag), lambda value: len(value) > 0, judge_one_release(manifest),
                            f"draft creation for {tag} has an unknown outcome", readback_action("stage"))
            # `resolve` failed the run on a second release: which one this run created is unknown, and a later
            # listing that shows one is no proof of the other's absence.
            if not found:
                raise Stop("unknown", f"draft creation for {tag} has an unknown outcome, and no release is visible",
                           readback_action("stage")) from None
            created = found[0]
            record.effect("create-draft-readback", release_id=created["id"], outcome="visible")
        except ApiError as error:
            entry.update(outcome="rejected", error=str(error))
            raise Stop("refused", f"the provider rejected draft creation: {error}",
                       "Read the releases back with `observe` and reconcile before staging again.",
                       error.detail) from None
        # Both sources validated the ID: the create answer just above, and the listing, which refuses a release
        # without a numeric ID.
        created_id = api_id(created.get("id"))
        settled = readback(lambda: gh.releases_for_tag(tag), lambda value: len(value) >= 1,
                           judge_records(manifest, created_id, lambda listed: listed))
        ids = [item.get("id") for item in settled]
        if not ids:
            # The listing may lag the write; an empty one shows no competitor, only that the draft is not visible yet.
            raise Stop("unknown", f"draft {created_id} was created, but it is not visible in the listing of "
                       f"the releases naming {tag}", "Read the releases for this tag back with `observe` before any "
                       f"further write; once the draft is visible, stage again to reconcile it. {CREATED_NOT_VISIBLE}")
        if ids != [created_id]:
            raise Stop("fail", f"after creating draft {created_id}, the releases naming {tag} are {ids}: a "
                       "competing writer created another", "Reconcile the competing releases; stage refuses until "
                       "exactly one draft names the tag.")
        release = settled[0]
        check_release(release, manifest, True, created_id)
        record.observations["draft"] = "created"
    release_id = release["id"]
    record.identities["release_id"] = release_id

    present, missing, failed = verify_release_assets(gh, release_id, manifest)
    if failed:
        raise failed[0]
    record.observations["assets_before"] = sorted(present)
    expected, uncertain = expected_assets(manifest), set()

    def upload_stop(status, message, action, detail=None):
        """A stop in the upload loop. After an upload of this run, its next action is chosen from one read of the
        release by its ID; before one (the upload gate), the stop is kept as it is, as the read before an upload
        does."""
        if not wrote_upload(record):
            return Stop(status, message, action, detail)
        current = attempt(lambda: gh.release(release_id))
        note, reads = also_failed([current.error]) if isinstance(current, Failed) else "", [current]
        reads = reads if isinstance(current, dict) else []
        return Stop(status, message + note, staging_action(reads, manifest, release_id, action), detail)
    for name in missing:
        listed = gh.release_assets(release_id)
        try:  # the upload gate: no upload follows a listing with an unapproved asset or an approved name listed twice
            judge_uploads(manifest, uncertain)(listed)
        except Stop as gate:  # `refused` before any write of this run, which `finish` makes `fail` after one
            raise upload_stop(gate.status, str(gate), gate.next_action) from None
        # An asset of this name that a competing writer uploaded meanwhile is left alone; the final pass judges it.
        if any(asset.get("name") == name for asset in listed):
            record.effect("upload", name=name, outcome="present-before-write")
            continue
        data = (unit / name).read_bytes()
        # The release is read last, just before the upload, and must still be a draft. There is no conditional
        # upload: a publication between this read and the upload is seen only by the final pass.
        current = gh.release(release_id)
        require(current is not None, f"draft {release_id} disappeared during staging")
        try:
            check_release(current, manifest, True, release_id)
        except Stop as stop:
            if wrote_upload(record):
                stop = Stop(stop.status, str(stop), staging_action([current], manifest, release_id, stop.next_action),
                            stop.detail)
            raise stop from None
        entry = record.write("upload", name=name)
        try:
            answer = gh.upload_asset(release_id, name, data, CONTENT_TYPES[expected[name]["role"]])
            if api_id(answer.get("id")) is None or answer.get("name") != name or answer.get("state") != "uploaded":
                # An answer that names no asset, another one, or an incomplete one does not show this upload applied:
                # it is read back.
                raise UnknownOutcome(f"POST release assets for {name} returned no valid asset ID, another name, or "
                                     "an incomplete state")
            entry["outcome"] = "applied"
        except UnknownOutcome as error:
            entry.update(outcome="unknown", error=str(error))
            unknown, again = f"the upload of {name} has an unknown outcome", ("Read the draft's assets back before any "
                                                                               "further write.")
            uncertain.add(name)
            assets = resolve(lambda: gh.release_assets(release_id),
                             lambda value: any(asset.get("name") == name and asset.get("state") == "uploaded"
                                               for asset in value), judge_uploads(manifest, uncertain), unknown, again,
                             upload_stop)
            # `resolve` failed the run on an unapproved asset or one listed twice, this run's upload under another
            # name included, before this asset's absence.
            visible = [asset for asset in assets if asset.get("name") == name]
            if not visible:
                raise upload_stop("unknown", f"{unknown} and the asset is not visible",
                                  "Read the draft's assets back again; stage again only once the asset's absence "
                                  "is confirmed.") from None
            # Judge the visible asset before any further write: a name alone does not show its state or bytes.
            try:
                reason = verify_asset(gh, visible[0], expected[name])
            except (ApiError, Stop) as failed_read:
                raise upload_stop("unknown", f"{unknown}, and reading it back failed: {failed_read}", again,
                                  getattr(failed_read, "detail", None)) from None
            if reason is not None:
                raise upload_stop("fail", f"{unknown}, and the visible asset (ID {visible[0]['id']}) differs from the "
                                  f"manifest: {reason}", RECONCILE_ASSET, repr(describe_asset(visible[0]))) from None
            record.effect("upload-readback", name=name, outcome="visible")
        except ApiError as error:
            # A rejected upload (for example a name a competing writer took) wrote nothing; the readback decides.
            entry.update(outcome="rejected", error=str(error))

    # The final pass: the draft receipt's identities and state come from it. A problem after an upload is a failure
    # (`finish` makes a refusal after a write `fail`); a run that wrote nothing refuses.
    final = release_snapshot(gh, manifest, release_id)
    uploaded = wrote_upload(record)
    problems = snapshot_problems(final, manifest, release_id, "stage", draft=True, agree=True)
    found = first_contradiction(problems, tuple(problems))
    if found is not None:
        fact, problem, note = found
        # This run's upload may have landed on a release published meanwhile: staging cannot repair that.
        action = problem.next_action
        if uploaded:
            action = staging_action(release_reads(final, release_id), manifest, release_id, action)
        status = "unknown" if fact == "agreement" and uploaded else problem.status  # reads that disagree decide nothing
        raise Stop(status, f"after staging, {problem}{note}", action, problem.detail)
    present = final.assets[0]
    record.observations["tag"] = record.identities["tag"] = final.tag
    record.identities["assets"] = [describe_asset(present[name]) for name in sorted(present)]
    record.observations.update({"release_state": "draft",
                                "authenticated_retrieval": "every asset's bytes match the manifest"})
    return "pass", "Qualify the draft assets (native and each declared route) before publish."


# --------------------------------------------------------------------------
# publish


def publish(ctx, record, gh, args):
    manifest = ctx.manifest
    tag, candidate = tag_name(manifest), manifest["candidate_commit"]
    draft = receipt_identities(ctx, "draft")
    release_id, receipted = draft["release_id"], draft["assets"]  # their shape is checked as the receipt loads
    record.identities["release_id"] = release_id
    record.limitations += [
        "Latest selection is observed through the provider's latest-release endpoint.",
        "Publication does not prove anonymous public download; a public-download receipt must follow.",
    ]
    observed_tag = check_tag(gh, manifest, record.observations)
    require_recorded_tag(tag, observed_tag, draft.get("tag"), "draft")
    # The release's own endpoint and the listing decide together whether an earlier run published it, and only while
    # both still read as this release: when either shows another release or the two disagree on its state, the run
    # refuses before any check that only a write needs, and a failed read of one hides no contradiction the other shows.
    # The exception is a pass that read no record of the release: there a failed or absent endpoint read settles
    # nothing, so the listing cannot stand in for it. When one read fails, the run escalates with no claim about the
    # release; when both fail, it refuses on the first failed read, which claims nothing either (an accepted limit).
    first = release_snapshot(gh, manifest, release_id, records_only=True)
    problems = snapshot_problems(first, manifest, release_id, "publish", draft=None, receipted=receipted, agree=True)
    for read in release_reads(first, release_id):  # its ID, tag, and target, before any other check of the pass
        require_ours(manifest, release_id, read, "first-pass", "refused", "on the run's first read",
                     failed_reads(problems))
    failed = [read for read in (first.endpoint, first.listing) if isinstance(read, Failed)]
    if len(failed) == 1 and not [read for read in release_reads(first, release_id) if read is not None]:
        conclude(manifest, release_id, failed[0], "first-pass", "refused", "on the run's first read")
    # With every record it read shown to be this run's release. Records that disagree with the draft receipt's assets
    # are judged with the final pass of a verify-only rerun; before a write, the pass just before it judges them.
    early = problems.pop("agreement", None)
    require_snapshot(problems)
    already = release_state(first.endpoint) == "published"
    answer = None  # GitHub's answer to the publication update, which no later read can show
    if already:
        # An earlier run published this release; verify it, write nothing.
        entry = record.effect("publish", release_id=release_id, outcome="already-published")
    else:
        require_workflows_match(ctx.workflows, candidate)  # only the write needs matching workflow files
        # The last pass before the write: the provider offers no conditional publication. An asset changed after its
        # read is judged by the readback below: the same change on two reads of the assets returns the release to
        # draft, and one only GitHub's answer or a release record shows ends the run unknown with no revert. Nothing
        # contains a tag, so the pass reads it last, and one that appeared or moved during the run's checks is not the
        # tag they allowed.
        moved_tag = tag_unchanged(tag, observed_tag, "publish", "Read the tag back with `observe` and reconcile it "
                                  "before publishing again. When the draft receipt records no tag, keeping the new tag "
                                  "means running stage again so that a new draft receipt records it.")
        require_snapshot(snapshot_problems(release_snapshot(gh, manifest, release_id), manifest, release_id, "publish",
                                           draft=True, receipted=receipted, tag=moved_tag, agree=True))
        # The write creates the tag only when none exists; it must not adopt one that appeared after staging.
        # (A verify-only rerun cannot tell its own earlier creation from a replacement, so it does not check this.)
        if draft.get("tag") is None and observed_tag is not None:
            refuse(f"the draft receipt records no tag, but tag {tag} now exists as {describe_tag(observed_tag)}",
                   "Reconcile the tag, then run stage again so that a new draft receipt records it.")
        entry = record.write("publish", release_id=release_id)
        try:
            answer, acknowledged = answer_record(
                gh.update_release(release_id, {"draft": False, "make_latest": "false"}), release_id)
            if not acknowledged:
                # An answer that names no release does not show the write applied; it is still judged below.
                raise UnknownOutcome("PATCH releases returned no valid release ID")
            entry["outcome"] = "applied"
        except UnknownOutcome as error:
            entry.update(outcome="unknown", error=str(error))
        except ApiError as error:
            entry.update(outcome="rejected", error=str(error))
            raise Stop("refused", f"the provider rejected publication: {error}",
                       "Read the release back and reconcile before publishing again.", error.detail) from None
    answered, waited = asset_keys(answer.get("assets")) if isinstance(answer, dict) else None, None
    if answered not in (None, asset_keys(receipted)):
        # GitHub's answer shows assets other than the draft receipt's: read the listing back until it shows them too,
        # or until a read shows neither list, which `contain_publication` then judges.
        shown = attempt(lambda: readback(lambda: asset_keys(gh.release_assets(release_id)),
                                         lambda value: value == answered,
                                         judge_asset_lists(answered, asset_keys(receipted))))
        waited = None if isinstance(shown, Failed) else problem_of(
            lambda: judge_asset_lists(answered, asset_keys(receipted))(shown))

    def contain(partial):
        contain_publication(gh, record, manifest, release_id, partial, snapshot_problems(
            partial, manifest, release_id, "publish", draft=False, receipted=receipted), entry["outcome"], receipted,
            answer, waited)
    final = release_snapshot(gh, manifest, release_id, settle=True, contain=contain, agree=asset_keys(receipted))
    problems = snapshot_problems(final, manifest, release_id, "publish", draft=False, receipted=receipted,
                                 tag=tag_recorded(tag, draft.get("tag"), "draft"), agree=True)
    if already and early is not None:
        problems.setdefault("agreement", early)  # a verify-only rerun's first records are judged too
    classify_publication(record, manifest, release_id, final, problems, entry["outcome"], answer)
    latest = gh.latest_release_id()
    present = final.assets[0]
    # The tag observed at entry is replaced by the final pass's, which is the tag the receipt binds.
    record.observations.update({"release_state": "published", "tag": final.tag, "latest_release_id": latest,
                                "assets_unchanged": True})
    record.identities.update({"tag_object": final.tag["tag_object"], "tag_object_type": final.tag["tag_object_type"],
                              "assets": [describe_asset(present[name]) for name in sorted(present)]})
    if latest == release_id:
        raise Stop("refused" if already else "fail",
                   f"GitHub selects release {release_id} as latest while public-download checks are open",
                   "Clear latest selection for this release by marking another release latest, then dispatch "
                   "publish again: it verifies the published release without writing and records the publication "
                   "receipt, whatever workflow changes main has taken meanwhile. If no other release exists, "
                   "escalate for a recorded maintainer decision; promotion is withheld until then.")
    return "pass", "Run the ordinary public downloads with fresh caches for each declared route, then promote."


def contain_publication(gh, record, manifest, release_id, partial, problems, outcome, receipted, answer, waited):
    """Decide containment from the first part of publish's readback pass: the assets and the endpoint.

    It runs before the listing and tag reads, which can wait for a lagging read, so that a changed release is returned
    to draft without that wait. A changed release is returned to draft even when its state reads are stale, since the
    assets are read by release ID. It never ends the run on a failed read, which would leave the listing and the tag
    unread: a failed read of the assets or of the release's endpoint is left to `classify_publication`, which judges it
    with the whole pass, so that it hides no contradiction that another read confirms. `outcome` is the publication
    write's (`already-published` on a verify-only rerun), `answer` GitHub's answer to it (None without one), and
    `waited` the refusal of a read in the wait for the answer's asset list that showed neither that list nor the
    draft receipt's (None for none).
    """
    already = outcome == "already-published"
    endpoint, assets = partial.endpoint, problems.get("assets")
    shown = {"tag_name": tag_name(manifest), "target_commitish": manifest["candidate_commit"]} | {
        field: value for field, value in answer.items() if value is not None} if isinstance(answer, dict) else None
    if isinstance(endpoint, Failed) and isinstance(assets, Stop):
        # The assets are confirmed to differ and the release's state is unread: no revert, the change reported first.
        # Identity first, as `classify_publication` judges it: an answer that shows another release, by a field it
        # carries, gets the escalation for an answer, `fail` once acknowledged, beside the change and the failed read.
        if shown is not None and not still_ours(shown, manifest, release_id):
            conclude(manifest, release_id, shown, "publish-answer", "unknown" if outcome == "unknown" else "fail",
                     "after publication, GitHub's answer to the update", f"; the release's assets differ from the "
                     f"draft receipt: {assets}; and its own endpoint was not read{failed_reads(problems)}",
                     assets.detail)
        conclude(manifest, release_id, endpoint, "publish-readback", "refused" if already else "unknown",
                 f"after publication, the release's assets differ from the draft receipt: {assets}",
                 detail=assets.detail)
    if isinstance(endpoint, Failed):
        return  # the release's state is unread: no revert, and the whole pass decides
    published = release_state(endpoint) == "published"
    # Identity first, as `classify_publication` judges it: an unacknowledged answer that shows another release gets the
    # escalation there, never the advice to publish again. Only a field the answer carries can show that.
    if outcome == "unknown" and not published and (shown is None or still_ours(shown, manifest, release_id)):
        # The release may be published anyway, so its assets are judged as the run that published judges them; with no
        # acknowledgement this run sends no revert, and a failed read of them leaves it unknown, named beside the state.
        lead = f"publishing release {release_id} has an unknown outcome"
        if isinstance(assets, Stop):
            conclude(manifest, release_id, endpoint, "unconfirmed-changed", "unknown", lead,
                     f", and its assets differ from the draft receipt: {assets}", assets.detail)
        conclude(manifest, release_id, endpoint, "unconfirmed", "unknown", lead, failed_reads(problems))
    answered = asset_keys(answer.get("assets")) if isinstance(answer, dict) else None
    # In this choice, only a field the answer carries can show another release: one it omits shows nothing.
    if isinstance(answer, dict) and assets is None and answered != asset_keys(receipted) and still_ours(
            shown, manifest, release_id):
        # The run's own asset read agrees with the draft receipt, but the answer does not, or shows no complete asset
        # list (GitHub documents one as required): one of the two was stale or faulty, so no revert is sent. An answer
        # that carries another release ID, tag, or target, acknowledged or not, gets the identity escalation instead
        # (`classify_publication`); an answer that omits them is judged on its assets as a read of this release would
        # be.
        listed = answered is not None
        withhold_revert(record, manifest, release_id, "after publication, GitHub's answer to the update " + (
            "shows assets that differ from the draft receipt" if listed else "shows no complete asset list"), None,
            endpoint, "the asset listing does not show them" if listed else "the asset listing alone does not show "
            "that no asset changed", "confirm-before-revert")
    if isinstance(assets, Stop):
        if already:
            # A verify-only rerun writes nothing: the containment write belongs to the run that published.
            conclude(manifest, release_id, endpoint, "verify-changed", "refused",
                     f"the release's assets differ from the draft receipt: {assets}", detail=assets.detail)
        why = f"after publication, the release's assets differ from the draft receipt: {assets}"
        # A record this run already read that no longer reads as its publication may now serve another release: no
        # revert is sent to it, whatever the read just before the revert shows. No record is read again for this.
        for read, kind in ((answer, "publish-answer"), (endpoint, "publish-readback")):
            if isinstance(read, dict) and not still_ours(read, manifest, release_id):
                withhold_revert(record, manifest, release_id, why, assets.detail, read,
                                "a record of it this run read no longer shows this run's publication", kind)
        if waited is not None:  # the run's reads of the assets disagree: no one read decides
            withhold_revert(record, manifest, release_id, why, assets.detail, endpoint, str(waited),
                            "confirm-before-revert")
        return_to_draft(gh, record, manifest, release_id, receipted, endpoint, why, assets.detail,
                        asset_change(partial, receipted), outcome == "unknown")


def classify_publication(record, manifest, release_id, final, problems, outcome, answer):
    """Decide the rest of publish's readback pass, once `contain_publication` returned; return only when every fact
    holds.

    Identity first: a record that no longer reads as this run's publication, in GitHub's answer to the update
    (`answer`, None without one) or in the pass, may now serve another release, so the run escalates rather than
    reconciling it by hand. Then the release's own endpoint decides whether it is published, since a draft there cannot
    tell a stale read of the draft from a real return to draft, whatever the listing or the answer shows; an endpoint
    whose read failed decides nothing, and a fact that another read, or the answer, confirmed to be wrong is reported
    before that failed read. Then the answer's other contradictions, and every other fact. After a write, a fact that
    contradicts it is a failure (unknown when the write's outcome is unknown, as when the answer names no release
    ID); on a verify-only rerun, a refusal.
    """
    already = outcome == "already-published"
    failed = "refused" if already else "fail"
    order = ("assets", "endpoint", "listing", "tag", "agreement")
    note, unacknowledged = failed_reads(problems, order), "unknown" if outcome == "unknown" else failed
    require_ours(manifest, release_id, answer, "publish-answer", unacknowledged,
                 "after publication, GitHub's answer to the update", note)
    for read in release_reads(final, release_id):
        require_ours(manifest, release_id, read, "publish-readback", unacknowledged, "after publication", note)
    endpoint, status = final.endpoint, failed
    readable = not isinstance(endpoint, Failed)
    # A `draft` that is neither true nor false is a contradiction, judged below by `check_release`.
    if readable and release_state(endpoint) not in ("published", "in no known state"):
        conclude(manifest, release_id, endpoint, "still-draft", "refused" if already else "unknown",
                 "after publication")
    # With the endpoint unread, the answer's state is not judged either: only the endpoint decides it.
    answered = None if answer is None else problem_of(lambda: check_release(answer, manifest,
                                                                            False if readable else None, release_id))
    if answered is not None:
        conclude(manifest, release_id, answer, "answer-wrong", unacknowledged,
                 f"after publication: GitHub's answer to the update shows that {answered}", note)
    if readable:
        found = first_contradiction(problems, order)
    else:
        found = confirmed_contradiction(problems, order)
        if found is None:  # a failed read: unknown after the write, with no revert
            conclude(manifest, release_id, endpoint, "publish-readback", "refused" if already else "unknown",
                     f"publishing release {release_id} has an unknown outcome" if outcome == "unknown"
                     else "after publication",
                     detail=getattr(endpoint.error, "detail", None))
        status = "unknown" if outcome == "unknown" else failed
    if found is not None:
        fact, problem, note = found
        if fact == "tag":
            raise Stop(status, f"after publication, {problem}{note}", "Reconcile the tag; promotion is withheld.",
                       problem.detail)
        if fact == "agreement":
            # The run's reads of the assets disagree (the asset agreement rule): no one read decides, so no revert is
            # sent; a verify-only rerun, which writes nothing, refuses.
            if already:
                conclude(manifest, release_id, endpoint, "confirm-before-revert", "refused", str(problem), note)
            withhold_revert(record, manifest, release_id, f"after publication, {problem}{note}", None, endpoint,
                            "no one read of the assets decides alone", "confirm-before-revert")
        raise Stop(status, f"after publication: {problem}{note}", problem.next_action, problem.detail)


def moved_reason(release, manifest, release_id):
    """What shows that a release record no longer reads as this run's publication (its ID, the manifest's tag, and
    the candidate as its target), or None. Messages name only `release_id` and manifest values."""
    candidate = manifest["candidate_commit"]
    if not isinstance(release, dict) or release.get("id") != release_id:
        return f"release {release_id}'s record names another release ID"
    if release.get("tag_name") != tag_name(manifest):
        return f"release {release_id} names another tag"
    if release.get("target_commitish") != candidate:
        return f"release {release_id} targets another commit than the candidate {candidate}"
    return None


def still_ours(release, manifest, release_id):
    """Whether a release record still reads as this run's publication: its ID, the manifest's tag, and the candidate."""
    return moved_reason(release, manifest, release_id) is None


REVERTED = ("by hand (the publisher never deletes or replaces an asset); promotion is withheld. Then, if the draft "
            "receipt recorded the tag, publish again on the same receipts; otherwise, since the publication created "
            "the tag, stage again and requalify, as Publisher, Recover, in docs/agents/release-unit.md describes. An "
            "approved asset deleted and uploaded again has a new ID, so it is not the receipted one even with the same "
            "bytes: that draft also needs stage again and requalification.")


def conclude(manifest, release_id, read, kind, status, lead, tail="", detail=None) -> typing.NoReturn:
    """End a run with a conclusion about this run's release: the one way `contain_publication`,
    `classify_publication`, `withhold_revert`, `return_to_draft`, and publish's first pass say what the release is or
    what to do with it by hand, apart from the sites the class check exempts by name (in the first pass, the shared
    pre-write check, which runs only once every record the pass read is shown to be this run's release). `read` is
    the latest read of the record the conclusion rests on, and `still_ours` (its ID, tag, and target) judges it
    first: a record that no longer reads as this run's publication, or that was not read (absent, a failed
    read, or `UNREAD`), gets only the escalation and no claim about its state. A kind without a claim (None) is only
    for a record that is not shown to be this run's publication."""
    # The claims about the release's state follow the record read: a `draft` that is not true or false shows neither.
    shows = {"a draft": "still reads as a draft", "published": "still reads as published"}.get(
        release_state(read), f"is {release_state(read)}") if isinstance(read, dict) else None
    claim, action, moved = {
        "first-pass": (None, None, PUBLISH_FIRST_PASS_MOVED),
        "publish-answer": (None, None, PUBLISH_ANSWER_MOVED),
        "publish-readback": (None, None, PUBLISH_READBACK_MOVED),
        "unconfirmed-changed": (f", it {shows}", MAY_BE_PUBLIC, PUBLISH_READBACK_MOVED),
        "unconfirmed": (f" and it {shows}", "Read the release back again; publish again only once it is "
                        "confirmed to be an unchanged draft.", PUBLISH_READBACK_MOVED),
        "verify-changed": ("", MAKE_DRAFT_BY_HAND, PUBLISH_READBACK_MOVED),
        "still-draft": (f", release {release_id} still reads as a draft at its own endpoint", CONFIRM_PUBLICATION,
                        PUBLISH_READBACK_MOVED),
        "answer-wrong": ("", "Reconcile the published release by hand; promotion is withheld.", PUBLISH_READBACK_MOVED),
        "withheld": (None, None, REVERT_CHECK_MOVED),
        "confirm-before-revert": ("", CONFIRM_BEFORE_REVERT, PUBLISH_READBACK_MOVED),
        "make-draft": ("", MAKE_DRAFT_BY_HAND, PUBLISH_READBACK_MOVED),
        "revert-answer": (None, None, REVERT_ANSWER_MOVED),
        "still-published": (f", the release {shows}", MAKE_DRAFT_BY_HAND, REVERT_READBACK_MOVED),
        "revert-unknown": (", and a read that shows a draft cannot tell the revert from the release before "
                           "publication", MAKE_DRAFT_BY_HAND, REVERT_READBACK_MOVED),
        "draft-again": ("; it is a draft again", f"Reconcile the draft's assets with the draft receipt {REVERTED}",
                        REVERT_READBACK_MOVED),
        "draft-again-unacknowledged": ("; it is a draft again", "GitHub did not acknowledge this run's request to "
                                       "publish the release, so another writer may have published it. It is now a "
                                       "draft, and it is published again only once its assets are reconciled with "
                                       f"the manifest {REVERTED}", REVERT_READBACK_MOVED),
    }[kind]
    if isinstance(read, dict) and still_ours(read, manifest, release_id) and claim is not None:
        raise Stop(status, f"{lead}{claim}{tail}", action, detail)
    if isinstance(read, dict):
        raise Stop(status, f"{lead}: {moved_reason(read, manifest, release_id)}{tail}", moved, detail)
    reading = "the run's first read of it" if kind == "first-pass" else "reading it back"
    unread = f"{reading} failed: {read.error}" if isinstance(read, Failed) else (
        "it reads as absent" if read is None else "the run was interrupted while reading it")
    raise Stop(status, f"{lead}: release {release_id} is not shown to be this run's publication, since "
               f"{unread}{tail}", UNREAD_ESCALATION, detail)


def require_ours(manifest, release_id, read, kind, status, lead, tail="", detail=None):
    """Escalate, through `conclude`, when a record that was read no longer reads as this run's publication."""
    if isinstance(read, dict) and not still_ours(read, manifest, release_id):
        conclude(manifest, release_id, read, kind, status, lead, tail, detail)


def withhold_revert(record, manifest, release_id, why, detail, read, reason=None,
                   kind="withheld") -> typing.NoReturn:
    """Send no revert to a release that may no longer be this run's publication, or whose change a second read does
    not confirm; `conclude` says what the operator does next."""
    record.effect("revert-to-draft", release_id=release_id, outcome="withheld")
    reason = reason or "the release is read again just before any revert"
    conclude(manifest, release_id, read, kind, "unknown", f"{why}; {reason}, so the publisher sent no revert",
             detail=detail)


def unreceipted(assets, receipted):
    """The listed assets that the draft receipt (`receipted`, None for none) does not record with the same ID, name,
    size, and state. A digest is judged against the manifest alone (`verify_asset`). With a receipt that binds each
    approved asset once, as `publish` requires, none of a listing that holds each approved name once is unreceipted
    exactly when that listing shows the receipt's assets."""
    def key(record):
        return repr(tuple(record.get(field) for field in RECEIPT_ASSET_FIELDS))
    kept = {key(record) for record in receipted or ()}
    return [] if receipted is None else [asset for asset in assets if key(asset) not in kept]


def asset_change(snapshot, receipted):
    """The change a pass's asset read shows, keyed by what two reads of the same change share: the set of (asset ID,
    name, kind) for each asset that is unapproved, listed twice, missing (no ID), or differing, from a read that
    refused and from one that did not alike. A listing of an approved name differs when it differs from the manifest
    or is `unreceipted`, so every asset the comparison with the draft receipt flags is in the change. No state,
    digest, size, listing order, or text is part of it. It is empty only for a read whose assets show no difference
    (none, or only a failed byte read), so every read whose assets fact stops the pass has a change, and it is None
    for a read that failed or a refusal that carries no change, which confirms nothing (`return_to_draft`)."""
    read = snapshot.assets
    if isinstance(read, Failed):
        if not isinstance(read.error, Stop) or read.error.change is None:
            return None
        change, assets = read.error.change
    else:
        assets, change = read[0].values(), {(None, name, "missing") for name in read[1]}
    return frozenset(change) | {(asset["id"], asset["name"], "differs") for asset in unreceipted(assets, receipted)}


def return_to_draft(gh, record, manifest, release_id, receipted, endpoint, why, detail, change,
                    unacknowledged) -> typing.NoReturn:
    """Contain a published release whose assets differ from the draft receipt: set it back to draft, then stop.

    This is the one write the publisher makes to undo another, and it is sent only for a confirmed change to a record
    that is still this run's publication. It sends only `draft: true`: it deletes nothing and sends no change to a
    tag or asset. It ends `fail` when GitHub acknowledged the revert and a readback shows this run's release as a
    draft, and `unknown` otherwise; `conclude` gives the next action from the latest read of the release (`endpoint`,
    the pass's, until the run reads it again). The release is this run's by its identity, not by who published it:
    when GitHub did not acknowledge this run's publication (`unacknowledged`), another writer may have published it,
    and the revert is sent all the same, which the `fail` says.
    """
    # A second read of the assets, judged as the pass judges them, confirms the change; one that agrees with the draft
    # receipt shows that one of the two reads was stale or faulty, and which one is unknown, so no revert is sent.
    # It is the pass's own asset check, bytes included, because the pass may have found the change only in the bytes.
    try:
        confirm = Snapshot(attempt(lambda: verify_release_assets(gh, release_id, manifest)), UNREAD, UNREAD, UNREAD,
                           UNREAD)
    except (KeyboardInterrupt, Interrupted):
        withhold_revert(record, manifest, release_id, why, detail, endpoint, "the run was interrupted while reading "
                        "its assets again before the revert", "confirm-before-revert")
    assets = snapshot_problems(confirm, manifest, release_id, "publish", draft=False, receipted=receipted).get("assets")
    if assets is None:
        withhold_revert(record, manifest, release_id, why, detail, endpoint, "a second read of its assets matches the "
                        "draft receipt", "confirm-before-revert")
    if not isinstance(assets, Stop):
        withhold_revert(record, manifest, release_id, why, detail, endpoint, f"reading its assets again before the "
                        f"revert failed ({assets})", "confirm-before-revert")
    if change is None or asset_change(confirm, receipted) != change:  # a revert needs the same change on two reads
        withhold_revert(record, manifest, release_id, why, detail, endpoint, "a second read of its assets shows "
                        f"another change ({assets})" if change is not None else "the first read of its assets keyed no "
                        f"change to confirm ({assets})", "confirm-before-revert")
    # The record is read again just before the revert, which is sent only while it is still this run's publication.
    # GitHub offers no conditional update, so an edit between this read and the revert is not seen.
    try:
        current = gh.release(release_id)
    except (KeyboardInterrupt, Interrupted):
        withhold_revert(record, manifest, release_id, why, detail, UNREAD)
    except ApiError as error:
        withhold_revert(record, manifest, release_id, why, detail, Failed(error))
    if not still_ours(current, manifest, release_id):
        withhold_revert(record, manifest, release_id, why, detail, current)
    # The revert is due: a second read confirmed the change, and the read just before it shows this run's release.
    record.revert_due = (release_id, why, detail)
    entry, moved, answer = record.write("revert-to-draft", release_id=release_id), False, None
    try:
        answer, acknowledged = answer_record(gh.update_release(release_id, {"draft": True}), release_id)
        # As for the publication answer: only an answer that names this release as a draft acknowledges the revert,
        # and one that names no release ID is judged all the same.
        moved = not still_ours(answer, manifest, release_id)
        if moved:
            entry.update(outcome="unknown", error="GitHub's answer to the revert shows a release that no longer reads "
                         "as this run's publication")
        elif not acknowledged:
            entry.update(outcome="unknown", error="PATCH releases returned no valid release ID")
        elif answer.get("draft") is not True:
            entry.update(outcome="unknown", error="GitHub's answer to the revert does not show a draft")
        else:
            entry["outcome"] = "applied"
    except (KeyboardInterrupt, Interrupted):
        conclude(manifest, release_id, current, "make-draft", "unknown",
                 f"{why}; the run was interrupted while returning it to draft", detail=detail)
    except UnknownOutcome as error:
        entry.update(outcome="unknown", error=str(error))
    except ApiError as error:
        entry.update(outcome="rejected", error=str(error))
        conclude(manifest, release_id, current, "make-draft", "unknown",
                 f"{why}; returning it to draft was rejected", detail=detail)
    if moved:
        # The revert reached a record that may now serve another release: no readback by its ID settles that.
        conclude(manifest, release_id, answer, "revert-answer", "unknown", f"{why}; GitHub's answer to the "
                 "revert", detail=detail)
    try:
        observed = readback(lambda: gh.release(release_id), lambda value: value and value.get("draft") is True,
                            judge_records(manifest, release_id, facts=False))
    except (KeyboardInterrupt, Interrupted):
        observed = UNREAD
    except ApiError as error:
        observed = Failed(error)
    # A record that no longer reads as this run's publication may now serve another release, draft or not: `conclude`
    # escalates it, and nothing is resent.
    lead = f"{why}; after returning it to draft"
    require_ours(manifest, release_id, observed, "still-published", "unknown", lead, detail=detail)
    if not isinstance(observed, dict) or observed.get("draft") is not True:
        conclude(manifest, release_id, observed, "still-published", "unknown", lead, detail=detail)
    if entry["outcome"] == "unknown":
        # The release was a draft before publication too, so a read that shows a draft may be a stale one: it is
        # recorded, but only a revert GitHub acknowledged settles the run.
        record.effect("revert-to-draft-readback", release_id=release_id, outcome="visible")
        conclude(manifest, release_id, observed, "revert-unknown", "unknown",
                 f"{why}; returning it to draft has an unknown outcome", detail=detail)
    conclude(manifest, release_id, observed, "draft-again-unacknowledged" if unacknowledged else "draft-again", "fail",
             why, detail=detail)


# --------------------------------------------------------------------------
# promote


def git_env(home, token=None):
    env = {**BUILDER.isolated_git_env(home), "GIT_TERMINAL_PROMPT": "0"}
    if token:
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credential}"})
    return env


def git_command(command, env):
    """Run one remote Git command; a test may replace this indirection to interleave a competing writer."""
    return subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


GIT = git_command


def remote_ref(remote, env):
    result = GIT(["git", "ls-remote", "--refs", remote, STABLE_REF], env)
    if result.returncode != 0:
        raise ApiError("git ls-remote", STABLE_REF, result.returncode, result.stderr, unit="exit")
    lines = [line.split("\t") for line in result.stdout.decode("utf-8", "replace").splitlines() if line]
    if any(len(line) != 2 or HEX40.fullmatch(line[0]) is None for line in lines):
        # A listing that is not `<object ID><tab><ref>` lines is outside text: name the read, not its output.
        raise ApiError("git ls-remote", STABLE_REF, body=result.stdout, reason="an unreadable listing")
    matches = [sha for sha, ref in lines if ref == STABLE_REF]
    require(len(matches) <= 1, f"{STABLE_REF} is listed more than once")
    return matches[0] if matches else None


def check_remote(remote, repository):
    if remote.startswith("https://"):
        require(remote == f"https://github.com/{repository}.git", "the Git remote must be the repository")
    else:
        require(Path(remote).is_absolute(), "a non-HTTPS Git remote must be an absolute local path (a test remote)")


def promotion_commit(work, env, catalog_commit, preimage, full_version):
    """Return the deterministic commit that holds the catalog tree on top of the preimage.

    The identity, dates, and message are fixed by the catalog commit and the preimage, so every run derives the same
    commit. With no preimage, the catalog commit itself is promoted.
    """
    if preimage is None:
        return catalog_commit
    git = ["git", "-C", str(work)]
    tree = object_id(run([*git, "rev-parse", f"{catalog_commit}^{{tree}}"], "reading the catalog tree", env=env),
                     "reading the catalog tree")
    stamp = run([*git, "show", "-s", "--format=%ct", catalog_commit], "reading the catalog date", env=env) + " +0000"
    identity = {"GIT_AUTHOR_NAME": BUILDER.CATALOG_IDENTITY, "GIT_AUTHOR_EMAIL": BUILDER.CATALOG_EMAIL,
                "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_NAME": BUILDER.CATALOG_IDENTITY,
                "GIT_COMMITTER_EMAIL": BUILDER.CATALOG_EMAIL, "GIT_COMMITTER_DATE": stamp}
    message = (f"Promote computer-use-linux {full_version} to latest-stable\n\n"
               f"Catalog-Commit: {catalog_commit}\nPreimage: {preimage}\n")
    result = subprocess.run([*git, "commit-tree", tree, "-p", preimage], env={**env, **identity},
                            input=message.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        refuse("deriving the promotion commit failed", detail=result.stderr.decode("utf-8", "replace"))
    return object_id(result.stdout.decode("utf-8", "replace").strip(), "deriving the promotion commit")


def parents(work, env, commit):
    listed = run(["git", "-C", str(work), "rev-list", "--parents", "-n", "1", commit], "reading parents", env=env)
    # The listing is the commit and then its parents, every one a full object ID.
    return [object_id(listed_id, "reading parents") for listed_id in listed.split() or [""]][1:]


def readback_action(operation, tail="before any further write"):
    """The recovery read for an unresolved run: `observe` covers the release, tag, and assets, not the stable ref."""
    if operation == "promote":
        return (f"Read {STABLE_REF} back with `git ls-remote` and compare it with the authorized preimage and the "
                "promotion commit this receipt records (`identities.promotion_commit`, bound before any push), "
                f"{tail}. Dispatching promote again with the same preimage is a retry, not a read: it verifies a ref "
                "already at the promotion commit without a write, and pushes a ref still at the preimage; it is also "
                "the route when no receipt, or no recorded promotion commit, is at hand.")
    action = f"Read the release, tag, and assets back with `observe`, {tail}."
    if operation == "stage":
        # The docs' stage recovery: an absent release is staged again, but a reported draft is waited for first.
        # An empty listing is taken as absence; a creation write with no release ID gets a second, later read first,
        # since the listing can lag a creation that applied.
        action += (" If it shows no release for the tag and this receipt records no draft-creation write, stage "
                   "again. A draft-creation write without a release ID (`sent` or `unknown`) may have applied while "
                   "the listing lags: wait at least a minute, and stage again only if a second `observe` still shows "
                   "no release. If a second draft later names the tag, each write step refuses until the one the "
                   "passing draft receipt does not name is removed by hand; then rerun that step (Publisher, Recover, "
                   "in docs/agents/release-unit.md). For a created draft, wait until `observe` shows it. "
                   f"{CREATED_NOT_VISIBLE}")
    return action


def remote_git(command, env, what):
    """Run a remote Git command through the GIT indirection; refuse on failure with stderr kept as local detail."""
    result = GIT(command, env)
    if result.returncode != 0:
        refuse(f"{what} failed (exit {result.returncode})", detail=result.stderr.decode("utf-8", "replace").strip())
    return result


def fetch_stable(work, env, remote, expected):
    """Fetch the stable ref's current commit (with its history) and require that it is `expected`."""
    remote_git(["git", "-C", str(work), "fetch", "--quiet", "--no-tags", remote,
                f"+{STABLE_REF}:refs/remotes/stable"], env, f"fetching {STABLE_REF}")
    fetched = object_id(run(["git", "-C", str(work), "rev-parse", "refs/remotes/stable"], "reading the fetched ref",
                            env=env), "reading the fetched ref")
    require(fetched == expected, f"{STABLE_REF} moved while it was read: a competing writer",
            "Observe the ref again and obtain authority for its current preimage.")


def promote(ctx, record, gh, args):
    manifest, unit, scratch = ctx.manifest, ctx.unit, Path(args.scratch)
    remote = args.git_remote or f"https://github.com/{args.repository}.git"
    check_remote(remote, args.repository)
    preimage = args.stable_preimage
    require(preimage == "absent" or HEX40.fullmatch(preimage or "") is not None,
            "--stable-preimage must be a full commit ID or 'absent'")
    expected_pre = None if preimage == "absent" else preimage
    tag, full_version = tag_name(manifest), manifest["allocation"]["full_version"]
    catalog = manifest["catalog"]
    release_id = receipt_identities(ctx, "publication")["release_id"]
    record.identities.update({"ref": STABLE_REF, "authorized_preimage": expected_pre,
                              "catalog_commit": catalog["commit"], "catalog_tree": catalog["tree"],
                              "release_id": release_id})
    record.limitations += [
        "The anonymous asset check retrieves the release assets only; launcher and client behavior belong to "
        "the public-download and route receipts.",
    ]

    observed_tag = check_tag(gh, manifest, record.observations)
    require(observed_tag is not None, f"tag {tag} does not exist; publish first")
    published = receipt_identities(ctx, "publication")
    require_recorded_tag(tag, observed_tag, {"tag_object": published["tag_object"],
                                             "tag_object_type": published["tag_object_type"]}, "publication")
    reconcile_tag = "Reconcile the tag with the receipts; the publisher never moves or replaces a tag."

    def promoted(problem_tag):
        """One pass over the published release: both records, its assets and their anonymous downloads, and the tag."""
        snapshot = release_snapshot(gh, manifest, release_id, downloads=True)
        return snapshot, snapshot_problems(snapshot, manifest, release_id, "promote", draft=False, tag=problem_tag,
                                           agree=True)

    first, problems = promoted(tag_unchanged(tag, observed_tag, "promote", reconcile_tag))
    require_snapshot(problems)
    present = first.assets[0]
    record.observations["published_assets"] = [describe_asset(present[name]) for name in sorted(present)]
    record.observations["anonymous_downloads"] = {name: status for name, (status, _) in first.downloads.items()}
    record.observations["latest_release_id"] = gh.latest_release_id()

    work = scratch / "catalog.git"
    env = git_env(scratch, gh.token if remote.startswith("https://") else None)
    run(["git", "init", "--quiet", "--bare", str(work)], "creating a scratch repository", env=env)
    bundle = unit / BUILDER.catalog_bundle_name(full_version)
    run(["git", "-C", str(work), "fetch", "--quiet", str(bundle), "refs/heads/catalog:refs/heads/catalog"],
        "reading the catalog bundle", env=env)
    commit = object_id(run(["git", "-C", str(work), "rev-parse", "refs/heads/catalog"], "reading the catalog commit",
                           env=env), "reading the catalog commit")
    require(commit == catalog["commit"], f"the catalog bundle holds {commit}, not {catalog['commit']}")
    forbidden = subprocess.run(["git", "-C", str(work), "rev-parse", "--verify", "--quiet",
                                f"{commit}:{CATALOG_FORBIDDEN_DIR}"], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE).returncode == 0
    require(not forbidden, f"the catalog tree holds {CATALOG_FORBIDDEN_DIR}: the workflow token cannot push it",
            "Rebuild the unit with a catalog tree that carries no workflow files.")

    try:
        observed = remote_ref(remote, env)
    except ApiError as error:
        refuse(f"cannot read {STABLE_REF}: {error}", detail=error.detail)
    record.observations["observed_preimage"] = observed
    stale = (f"{STABLE_REF} is {observed or 'absent'}, not the authorized preimage {expected_pre or 'absent'}: "
             "the ref is stale or a competing writer moved it")
    if observed is not None:
        fetch_stable(work, env, remote, observed)
    target = None
    if observed == expected_pre:
        target = promotion_commit(work, env, commit, expected_pre, full_version)
    elif observed is not None:
        # A rerun after an earlier promotion: the ref may already be the commit this preimage derives.
        if expected_pre is None:
            already = observed == commit
        else:
            already = parents(work, env, observed) == [expected_pre]
            already = already and observed == promotion_commit(work, env, commit, expected_pre, full_version)
        require(already, stale, "Obtain authority for the observed preimage, then promote again.")
        target = observed
    else:
        refuse(stale, "Obtain authority for the observed preimage, then promote again.")
    record.identities["promotion_commit"] = target

    if observed == target:
        record.effect("push", ref=STABLE_REF, commit=target, outcome="already-promoted")
    else:
        # A fast-forward from the observed preimage, leased on that preimage (or, for an absent ref, on its absence):
        # the remote refuses the update if the ref moved, was rewound, was deleted, or appeared since the observation.
        lease = f"--force-with-lease={STABLE_REF}:{observed or ''}"
        # The whole pass again, as the last read before the push: a fact lost or changed since the first pass
        # withholds it.
        try:
            require_snapshot(promoted(tag_unchanged(tag, observed_tag, "promote", reconcile_tag))[1])
        except Stop as stop:
            raise Stop(stop.status, f"just before the push: {stop}", stop.next_action, stop.detail) from None
        entry = record.write("push", ref=STABLE_REF, commit=target, preimage=expected_pre)
        check_boundary()  # the last check before Git runs the push: a signal after it is in flight
        result = GIT(["git", "-C", str(work), "push", "--porcelain", "--no-verify", lease, remote,
                      f"{target}:{STABLE_REF}"], env)
        entry["exit"] = result.returncode
        entry["outcome"] = outcome = push_outcome(result, target)
        try:
            final = remote_ref(remote, env)
        except ApiError as error:
            if outcome not in Record.WROTE:
                raise  # Git reported that this push wrote nothing: a failed read before any write
            raise Stop("unknown", f"cannot read {STABLE_REF} back after the push: {error}",
                       readback_action("promote"), error.detail) from None
        record.observations["final_ref"] = final
        if final == target and outcome == "unknown":
            # The ref shows the target, but Git did not show that this push put it there: recorded as seen, not written.
            record.effect("push-readback", ref=STABLE_REF, commit=target, outcome="visible")
        if final != target:
            if outcome == "unknown":
                raise Stop("unknown", f"the push to {STABLE_REF} exited {result.returncode} without a refusal, and the "
                           f"ref reads {final or 'absent'}", readback_action("promote"),
                           result.stderr.decode("utf-8", "replace"))
            if outcome != "rejected":
                raise Stop("fail", f"{STABLE_REF} reads {final or 'absent'} after the push, not {target}: a "
                           "competing writer", "Reconcile the stable ref; promotion is withheld.")
            if final == expected_pre:
                raise Stop("fail", f"the push to {STABLE_REF} was not applied; the ref still holds the preimage",
                           "Promote again once the cause is resolved.",
                           result.stderr.decode("utf-8", "replace"))
            raise Stop("fail", f"ref moved: the remote refused the leased push, and {STABLE_REF} reads "
                       f"{final or 'absent'}, not the observed preimage {observed or 'absent'}",
                       "Observe the ref and obtain authority for its current preimage; the push is not retried.",
                       result.stderr.decode("utf-8", "replace"))

    readback_repo = scratch / "readback.git"
    try:
        run(["git", "init", "--quiet", "--bare", str(readback_repo)], "creating a scratch repository", env=env)
        remote_git(["git", "-C", str(readback_repo), "fetch", "--quiet", "--no-tags", remote,
                    f"{STABLE_REF}:refs/heads/readback"], env, f"reading {STABLE_REF} back")
        fetched = object_id(run(["git", "-C", str(readback_repo), "rev-parse", "refs/heads/readback"], "reading back",
                                env=env), "reading back")
        tree = object_id(run(["git", "-C", str(readback_repo), "rev-parse", "refs/heads/readback^{tree}"],
                             "reading back", env=env), "reading back")
        parent_list = parents(readback_repo, env, fetched)
    except Stop as stop:
        # A failed read is not a contradiction: after a write the outcome stays unknown until a readback resolves it,
        # and a run that wrote nothing refuses.
        raise Stop("unknown" if record.wrote else "refused", f"{STABLE_REF} could not be read back: {stop}",
                   readback_action("promote"), stop.detail) from None
    if (fetched, tree, parent_list) != (target, catalog["tree"], [expected_pre] if expected_pre else []):
        raise Stop("fail", f"{STABLE_REF} reads back as {fetched} with tree {tree} and parents {parent_list}",
                   "Reconcile the stable ref.")
    record.observations["stable_readback"] = {"commit": target, "tree": tree, "parents": parent_list}
    if observed != target:
        # And once more after the push: the lease covers only the ref, so a fact changed during the push is seen
        # here. A failed read leaves the run unknown unless another fact is confirmed to contradict the release. A tag
        # that changed fails the run with the tag's repair; an asset or a download that is missing or differs, with
        # the promoted release's; any other fact keeps its own.
        final, problems = promoted(tag_recorded(tag, observed_tag, "publication"))
        but = f"after the push, {STABLE_REF} names the promotion commit, but"
        found = first_contradiction(problems, ("tag", *problems))
        if found is not None:
            fact, problem, note = found
            repair = {"tag": RESTORE_PROMOTED_TAG, "assets": REPAIR_PROMOTED_RELEASE,
                      "downloads": REPAIR_PROMOTED_RELEASE,
                      "agreement": f"{STABLE_REF} already names this release. {ASSETS_DISAGREE_READ}"}.get(
                fact, problem.next_action)
            # Reads that disagree decide nothing, as in stage: unknown after the push, refused when it wrote nothing.
            status = ("unknown" if record.wrote else problem.status) if fact == "agreement" else "fail"
            raise Stop(status, f"{but} {problem}{note}", repair, problem.detail)
        present = final.assets[0]
        record.observations["assets_after_push"] = {
            "published_assets": [describe_asset(present[name]) for name in sorted(present)],
            "anonymous_downloads": {name: status for name, (status, _) in final.downloads.items()}}
        # The ref last, as every pass ends on the identity its write set: a competing writer that moved it during
        # these checks is seen. (A rerun that found the ref promoted has its readback as its last read.)
        try:
            final_ref = remote_ref(remote, env)
        except ApiError as error:
            raise Stop("unknown" if record.wrote else "refused", f"cannot read {STABLE_REF} at the end of the "
                       f"readback: {error}", readback_action("promote"), error.detail) from None
        record.observations["final_ref"] = final_ref
        if final_ref != target:
            raise Stop("fail", f"{STABLE_REF} reads {final_ref or 'absent'}, not {target}: a competing writer moved it "
                       "after the readback", "Reconcile the stable ref; promotion is withheld.")
    return "pass", "Record the promotion receipt; the release unit is the stable catalog."


RESTORE_PROMOTED_TAG = (
    f"{STABLE_REF} now names this release, but its tag no longer is the tag object that the publication receipt "
    "records; promotion is not recorded as passing. Restore that tag object by hand, outside the publisher, then "
    f"dispatch promote again with the same preimage: it verifies {STABLE_REF} without a write and checks the tag and "
    f"the assets again. The publisher does not move {STABLE_REF} back.")
PUSH_REFUSED = ("[rejected]", "[remote rejected]")
PUSH_APPLIED = (" ", "+", "*")  # Git's porcelain flags for a fast-forward, a forced update, and a new ref


def push_outcome(result, target):
    """Classify a promotion push: the one place that decides its outcome from what Git reported.

    A decisive porcelain line for `<target>:refs/heads/latest-stable` decides first: `=` means the remote already held
    the target, so this push moved nothing (`already-promoted`); ` `, `+`, or `*` an update the remote applied
    (`applied`); `!` with a [rejected] or [remote rejected] summary a refusal (`rejected`). Without one, a zero exit is
    `applied`, and a non-zero exit is `unknown`: any other `!` line ([remote failure] means the remote did not report
    the update), or none, may hide an update the remote applied before its answer was lost. No readback changes this
    outcome; the caller records what a readback shows as an effect of its own.
    """
    line = None
    for fields in (text.split("\t") for text in result.stdout.decode("utf-8", "replace").splitlines()):
        if len(fields) >= 3 and fields[1] == f"{target}:{STABLE_REF}":
            line = fields
    if line is not None and line[0] == "=":
        return "already-promoted"
    if line is not None and line[0] in PUSH_APPLIED:
        return "applied"
    if line is not None and line[0] == "!" and line[2].startswith(PUSH_REFUSED):
        return "rejected"
    return "applied" if result.returncode == 0 else "unknown"


REPAIR_PROMOTED_RELEASE = (
    f"{STABLE_REF} now names this release, but the release no longer serves the manifest's assets; promotion is not "
    "recorded as passing. Read the release back with `observe`. Restore a missing asset by hand, outside the "
    "publisher, with exactly the manifest's bytes from the retained release unit, then dispatch promote again with "
    f"the same preimage: it verifies {STABLE_REF} without a write and checks the assets again. An asset that cannot "
    "be restored with those bytes needs a recorded maintainer decision (Publisher, Recover, in "
    "docs/agents/release-unit.md); the publisher does not move the stable ref back.")


# --------------------------------------------------------------------------
# observe and check


RELEASE_FACTS = ("draft", "prerelease", "tag_name", "target_commitish")  # the fields `check_release` judges


def release_fields(release):
    """The fields of one read of a release that `check_release` judges, or None when it reads as absent."""
    return None if release is None else {key: release.get(key) for key in RELEASE_FACTS}


def listed_assets(record):
    """The asset IDs and names that one record of a release lists: None when it lists none, and "malformed" when its
    list does not hold assets with an ID and a name."""
    assets = record.get("assets")
    if assets is not None and asset_keys(assets) is None:
        return "malformed"
    return None if assets is None else [{"id": asset["id"], "name": asset["name"]} for asset in assets]


def observed_release(gh, release):
    """What `observe` shows of one release: each read whose asset list `publish` compares, beside the listing's."""
    shown = {**{key: release.get(key) for key in ("id", "draft", "prerelease", "target_commitish")},
             "assets": [describe_asset(asset) for asset in gh.release_assets(release.get("id"))],
             "listing_assets": listed_assets(release)}
    # The release's own endpoint beside the listing: publish refuses while their states or asset lists differ.
    endpoint = gh.release(release.get("id"))
    fields = release_fields(endpoint)
    return {**shown, "endpoint": None if fields is None else {**fields, "assets": listed_assets(endpoint)}}


def observe(args):
    """Read the version's release destination; writes nothing."""
    publisher_identity()
    require(args.repository == REPOSITORY, f"this publisher serves only {REPOSITORY}")
    gh = github_for(args)
    try:
        version = BUILDER.parse_version(args.full_version)
    except BUILDER.Refusal:
        refuse("--full-version is not a valid full version")
    tag = tag_for(version.group(0))
    releases = gh.releases_for_tag(tag)
    observed_tag = gh.tag(tag)
    if args.publication_state:
        require(len(releases) <= 1, f"{len(releases)} releases name {tag}; the publication state is ambiguous")
        observed = {"tag_object": observed_tag and observed_tag["tag_object"],
                    "tag_object_type": observed_tag and observed_tag["tag_object_type"],
                    "release_id": releases[0]["id"] if releases else None}
        return {"schema": PUBLICATION_STATE_SCHEMA, "status": "pass", "repository": args.repository,
                "tag_ref": f"refs/tags/{tag}", **{key: observed[key] for key in PUBLICATION_IDENTITIES}}
    return {
        "observed_at": now(), "repository": args.repository, "tag_ref": f"refs/tags/{tag}", "tag": observed_tag,
        "releases": [observed_release(gh, release) for release in releases],
        "latest_release_id": gh.latest_release_id(),
    }


def check(args, scratch):
    """Validate a unit and an operation's receipts: no token, no request, no write."""
    ctx = prepare(args, args.operation, scratch)
    return {"status": "valid", "operation": args.operation, "manifest_sha256": ctx.digest,
            "full_version": ctx.manifest["allocation"]["full_version"], "procedure_revision": ctx.revision,
            **ctx.workflows, "receipts": ctx.evidence}


class Operation(typing.NamedTuple):
    kind: str
    receipts: tuple
    route_receipts: bool
    run: typing.Callable


def required_receipts(operation, manifest):
    """Return the passing receipts `operation` requires for `manifest`'s declared routes."""
    spec = OPERATIONS[operation]
    routes = declared_routes(manifest) if spec.route_receipts else ()
    return spec.receipts + tuple(("route", route) for route in routes)


# Each write operation: the receipt it emits, its non-route receipts, whether it requires one route receipt per
# declared route, and its effect.
OPERATIONS = {
    "stage": Operation("draft", (("construction", None),), False, stage),
    "publish": Operation("publication", (("draft", None), ("native", None)), True, publish),
    "promote": Operation("promotion", (("publication", None), ("public-download", None)), True, promote),
}


# --------------------------------------------------------------------------
# CLI


def add_common(parser, unit=True):
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", DEFAULT_API))
    parser.add_argument("--uploads-url", default=DEFAULT_UPLOADS)
    parser.add_argument("--download-base", default=DEFAULT_DOWNLOADS)
    if unit:
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--unit", help="constructed unit directory")
        source.add_argument("--unit-archive", help="tar of the unit directory's files")
        parser.add_argument("--manifest-sha256", required=True, help="manifest digest recorded at review")
        parser.add_argument("--receipt", action="append", default=[], help="prerequisite receipt file (repeatable)")
        parser.add_argument("--receipt-sha256", action="append", default=[],
                            help="prerequisite receipt by digest, read from a --receipt-dir (repeatable)")
        parser.add_argument("--receipt-dir", action="append", default=[],
                            help="directory holding receipts named by --receipt-sha256 (repeatable)")
        parser.add_argument("--receipt-out", help="write this run's receipt here")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in OPERATIONS:
        sub = commands.add_parser(name, help=f"run in {WORKFLOW_PATH} only")
        add_common(sub)
        if name == "promote":
            sub.add_argument("--stable-preimage", required=True, help="authorized preimage commit, or 'absent'")
            sub.add_argument("--git-remote", help="defaults to the repository on github.com")
    sub = commands.add_parser("check", help="validate a unit and an operation's receipts; no token, no write")
    add_common(sub)
    sub.add_argument("--operation", required=True, choices=sorted(OPERATIONS))
    sub = commands.add_parser("observe", help="read the release destination back; writes nothing")
    add_common(sub, unit=False)
    sub.add_argument("--full-version", required=True)
    sub.add_argument("--publication-state", action="store_true",
                     help="emit the builder's publication-state record instead of the full observation")
    return parser


def in_actions():
    return os.environ.get("GITHUB_ACTIONS") == "true"


def report_refusal(error):
    """A refusal of `check` or `observe`: the message is public-safe; outside text only reaches a local terminal."""
    print(f"fork-release publish: refused: {error}", file=sys.stderr)
    detail = getattr(error, "detail", None)
    if detail and not in_actions():
        print(detail, file=sys.stderr)


def public_summary(receipt, text):
    """What an Actions log shows of a receipt: statuses, digests, identifiers, effects, the procedure revision, and the
    next action."""
    effects = [{key: entry[key] for key in ("action", "outcome", "name", "release_id", "ref", "commit") if key in entry}
               for entry in receipt["observations"].get("effects", [])]
    return {"status": receipt["status"], "kind": receipt["kind"], "manifest_sha256": receipt["manifest_sha256"],
            "receipt_sha256": sha256_bytes(text.encode()), "procedure_revision": receipt["procedure_revision"],
            "identities": receipt["identities"], "effects": effects, "next_action": receipt["next_action"]}


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command in ("observe", "check"):
        if args.command == "observe" and in_actions() and not args.publication_state:
            # The full observation prints provider fields that are not validated; workflow logs are public.
            print("fork-release publish: refused: the full observation is local-only; in Actions, use "
                  "--publication-state", file=sys.stderr)
            return EXIT["refused"]
        with tempfile.TemporaryDirectory(prefix="cul-publish-") as scratch:
            try:
                output = observe(args) if args.command == "observe" else check(args, scratch)
            except (Stop, ApiError) as error:
                report_refusal(error)
                return EXIT["refused"]
            except Exception as error:  # no traceback: name the type; the text reaches only a local terminal
                print(f"fork-release publish: refused: an unexpected {type(error).__name__}", file=sys.stderr)
                if not in_actions():
                    print(str(error), file=sys.stderr)
                return EXIT["refused"]
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0

    operation = OPERATIONS[args.command]
    record = Record(args.command, operation.kind, args)
    message = detail = None
    status, next_action, interrupted = "unknown", None, False  # every path below sets the outcome
    boundary = record.boundary  # SIGTERM and SIGINT stop the run, until its outcome is decided
    handlers = {signum: signal.signal(signum, boundary) for signum in (signal.SIGTERM, signal.SIGINT)}
    try:
        try:
            # Cleanup runs inside the interruption boundary: a signal during it still ends in a receipt.
            with tempfile.TemporaryDirectory(prefix="cul-publish-") as scratch:
                args.scratch = scratch
                check_context(args)
                gh = github_for(args)
                ctx = prepare(args, args.command, scratch)
                record.revision, record.evidence, record.prerequisites = ctx.revision, [
                    {"name": MANIFEST_NAME, "sha256": ctx.digest}], ctx.evidence
                record.identities.update(common_identities(ctx, args))
                record.observations["workflows"] = ctx.workflows
                status, next_action = operation.run(ctx, record, gh, args)
        except Stop as stop:
            status, next_action, message, detail = stop.status, stop.next_action, str(stop), stop.detail
        except UnknownOutcome as error:
            status, message = "unknown", str(error)
            next_action = readback_action(args.command)
        except ApiError as error:
            # A failed read: before any write, a refusal; after one, the run's outcome is unresolved.
            status, message, detail = ("unknown" if record.wrote else "refused"), str(error), error.detail
            next_action = readback_action(args.command, "then reconcile")
        except (KeyboardInterrupt, Interrupted):
            interrupted = True
        except Exception as error:  # the receipt boundary: every other failure still ends in a receipt
            status = "unknown" if record.wrote else "refused"
            message = f"the run stopped on an unexpected {type(error).__name__}"
            detail = str(error)
            next_action = readback_action(args.command)
        boundary.decide()  # a signal before this raises here, inside the boundary
    except (KeyboardInterrupt, Interrupted):
        # An interruption while one of the handlers above recorded the outcome: the run ends interrupted.
        interrupted = True
    # From here until the receipt is written and reported, a signal changes nothing: the boundary has raised its one
    # exception or was closed, so a cancellation cannot end the run without a receipt or change the outcome it records.
    boundary.decide()
    try:
        return finish(args, record, status, next_action, message, detail, interrupted)
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def finish(args, record, status, next_action, message, detail, interrupted=False):
    """Write the run's receipt and report it; return the exit code for its status. A run that caught an interruption
    ends interrupted, and so does one that would pass after its boundary took a signal whose exception was swallowed;
    a handler that recorded the interruption keeps its own outcome."""
    if interrupted or (status == "pass" and record.boundary.signum is not None):
        status = "unknown" if record.wrote else "refused"
        message = "the run was interrupted" + (" after a write was sent" if record.wrote else " before any write")
        next_action, detail = readback_action(args.command), None
        effects = record.observations["effects"]
        if record.revert_due and not any(entry["action"] == "revert-to-draft" for entry in effects):
            # Interrupted, or stopped by a swallowed signal, between the revert becoming due and its write being
            # recorded.
            release_id, why, detail = record.revert_due
            record.effect("revert-to-draft", release_id=release_id, outcome="withheld")
            status, next_action = "unknown", INTERRUPTED_BEFORE_REVERT
            message = f"{why}; the run was interrupted before the revert was sent, so the publisher sent no revert"
    if message:
        record.observations["result"] = message
        # A refusal after this run's first write is a failed operation, not a clean refusal.
        if status == "refused" and record.wrote:
            status = "fail"
    receipt = record.receipt(status, next_action)
    text = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    code = EXIT[status]
    if args.receipt_out:
        try:
            Path(args.receipt_out).write_text(text, encoding="utf-8")
        except OSError as error:  # no traceback: name the type; the text reaches only a local terminal
            # The receipt is the run's record: a run that would pass without it exits as failed.
            code = code or EXIT["fail"]
            print(f"fork-release publish: the receipt could not be written: {type(error).__name__}", file=sys.stderr)
            if not in_actions():
                print(str(error), file=sys.stderr)
    if in_actions():
        print(json.dumps(public_summary(receipt, text), indent=2, sort_keys=True))
        result = receipt["observations"].get("result")  # the redacted message: public-safe by construction
        print(f"fork-release publish: {status}" + (f": {result}" if result else ""), file=sys.stderr)
    else:
        print(text, end="")
        if message:
            print(f"fork-release publish: {status}: {message}", file=sys.stderr)
        if detail:
            print(detail, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
